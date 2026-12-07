"""LINE study planner. Run with --demo to try it without a LINE account."""
import argparse
import base64
import hashlib
import hmac
import json
from collections import Counter, defaultdict
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from uuid import uuid4
from urllib.request import Request, urlopen

DAYS = ('จันทร์', 'อังคาร', 'พุธ', 'พฤหัสบดี', 'ศุกร์', 'เสาร์', 'อาทิตย์')
DAY_PATTERN = '|'.join(DAYS)
CLOCK = r'(?:[01]?\d|2[0-3]):[0-5]\d'
EXAMPLE = """คณิต 4 ชม. หนัก / ฟิสิกส์ 3 ชม. หนัก / อังกฤษ 2 ชม. เบา / ไทย 1 ชม. เบา
เวลาว่าง จันทร์ 90 / อังคาร 60 / พุธ 120 / พฤหัสบดี 60 / ศุกร์ 90 / เสาร์ 150 / อาทิตย์ 150 นาที
พัก 10
เกณฑ์หนัก 20
วันจันทร์เริ่มด้วยคณิต"""
HELP = ('ส่งเป้าหมายและเวลาว่างตามตัวอย่างนี้\n\n' + EXAMPLE
        + '\n\nระบุเวลาจริงได้ เช่น จันทร์ 18:00–20:00 กินข้าว 19:00–19:30'
        + '\nถ้าว่างเวลาเดียวกันทั้งสัปดาห์ เช่น ว่างทุกวันช่วง 19:00–21:00'
        + '\nวันที่ไม่ได้ระบุถือว่าว่าง 0 นาที ถ้าไม่ระบุระดับจะใช้ระดับเบา')


def interval(text):
    matched = re.fullmatch(f'({CLOCK})\\s*[-–]\\s*({CLOCK})', text)
    if not matched:
        raise ValueError('ใช้ช่วงเวลาแบบ 18:00–20:00 ในวันเดียวกัน')
    def minutes(clock):
        hour, minute = map(int, clock.split(':'))
        return 60 * hour + minute
    start, end = map(minutes, matched.groups())
    if start >= end:
        raise ValueError('เวลาเริ่มต้องอยู่ก่อนเวลาจบ')
    return start, end


def parse(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError('กรอกเป้าหมายและเวลาว่างคนละบรรทัด')
    goals, heavy, free, locks = {}, set(), {}, {}
    rest, threshold = 10, 20
    subjects = re.sub(r'^สัปดาห์นี้อยากอ่าน\s*|^เป้าหมาย\s*[:：]?\s*', '', lines[0])
    pattern = r'([^/\d]+?)\s*(\d+(?:\.\d+)?)\s*(ชม\.?|ชั่วโมง|นาที)\s*(หนัก|เบา)?'
    position = 0
    for match in re.finditer(pattern, subjects):
        if subjects[position:match.start()].strip(' /,'):
            raise ValueError('ตรวจรูปแบบเป้าหมายรายวิชา')
        position = match.end()
        name, amount, unit, level = match.groups()
        name = name.strip(' /,')
        value = Fraction(amount) * (1 if unit == 'นาที' else 60)
        if (not name or name.endswith(('-', '−', '+')) or len(name) > 30
                or name in goals or not 1 <= value <= 10080 or value.denominator != 1):
            raise ValueError('ใช้ชื่อวิชาไม่ซ้ำและระบุเป้าหมายเป็นเวลาที่แปลงเป็นนาทีเต็มได้')
        goals[name] = int(value)
        if level == 'หนัก':
            heavy.add(name)
    if not goals or len(goals) > 12 or subjects[position:].strip(' /,'):
        raise ValueError('กรอก 1–12 วิชา เช่น คณิต 4 ชม. หนัก / อังกฤษ 2 ชม. เบา')
    availability = re.sub(r'^เวลาว่าง\s*[:：]?\s*', '', lines[1]).replace('พฤหัส ', 'พฤหัสบดี ')
    daily = re.fullmatch(r'(?:ว่าง\s*)?ทุกวัน\s*(?:ช่วง\s*)?(.+)', availability)
    parts_by_day = [f'{day} {daily[1]}' for day in DAYS] if daily else availability.split('/')
    for part in parts_by_day:
        match = re.fullmatch(rf'(?:วัน)?({DAY_PATTERN})\s+(.+)', part.strip())
        if not match or match[1] in free:
            raise ValueError('ระบุวันละครั้ง เช่น จันทร์ 90 / อังคาร 60 นาที')
        day, value = match.groups()
        if re.fullmatch(r'\d+\s*(?:นาที)?', value):
            length = int(value.split('นาที')[0])
            if length > 1440:
                raise ValueError('เวลาว่างต่อวันต้องไม่เกิน 1,440 นาที')
            free[day] = (False, [(0, length)] if length else [])
            continue
        parts = re.split(r'\s+(?:กินข้าว|ไม่ว่าง)\s+', value)
        start, end = interval(parts[0])
        blocks = []
        cursor = start
        for first, last in sorted(map(interval, parts[1:])):
            if first >= end or last <= cursor:
                continue
            if first > cursor:
                blocks.append((cursor, first))
            cursor = max(cursor, last)
        if cursor < end:
            blocks.append((cursor, end))
        free[day] = (True, blocks)
    for option in lines[2:]:
        if (match := re.fullmatch(r'(พัก|เกณฑ์หนัก)\s+(\d+)\s*(?:นาที)?', option)):
            value = int(match[2])
            if value > 120:
                raise ValueError('เวลาพักและเกณฑ์หนักต้องอยู่ระหว่าง 0–120 นาที')
            if match[1] == 'พัก':
                rest = value
            else:
                threshold = value
        elif (match := re.fullmatch(rf'(?:วัน)?({DAY_PATTERN})\s*เริ่มด้วย\s*(.+)', option)):
            if match[2] not in goals or not free.get(match[1], (False, []))[1] or match[1] in locks:
                raise ValueError('วันที่ล็อกต้องมีเวลาว่าง และวิชาที่ล็อกต้องอยู่ในเป้าหมาย')
            locks[match[1]] = match[2]
        else:
            raise ValueError('ตรวจบรรทัดตั้งค่า เช่น พัก 10 หรือ วันจันทร์เริ่มด้วยคณิต')
    return goals, heavy, free, locks, rest, threshold


def plan(goals, heavy, free, locks, rest, threshold):
    best = None
    for max_session in (35, 40, 45, 50, 55, 60):
        for extra_break in (False, True):
            for alternate in (False, True):
                remaining = goals.copy()
                schedule, heavy_pairs = {}, 0
                for day in DAYS:
                    sessions = schedule[day] = []
                    for start, end in free.get(day, (False, []))[1]:
                        cursor = start
                        while cursor < end:
                            previous = sessions[-1] if sessions else None
                            if previous:
                                cursor = max(cursor, previous[2] + rest)
                            choices = []
                            for name, left in remaining.items():
                                if not sessions and day in locks and name != locks[day]:
                                    continue
                                adjacent_heavy = bool(previous and previous[0] in heavy and name in heavy)
                                begin = max(cursor, previous[2] + threshold) if adjacent_heavy and extra_break else cursor
                                # Reserve one minute for each future locked start of this subject.
                                reserve = sum(locks.get(future) == name for future in DAYS[DAYS.index(day)+1:])
                                length = min(left - reserve, max_session, end - begin)
                                if length <= 0:
                                    continue
                                penalty = int(adjacent_heavy and begin - previous[2] < threshold)
                                ratio = Fraction(left, goals[name])
                                rank = (-penalty, ratio, length) if alternate else (length, ratio, -penalty)
                                choices.append((rank, name, begin, length, penalty))
                            if not choices:
                                break
                            _, name, begin, length, penalty = max(choices, key=lambda choice: choice[0])
                            cursor = begin + length
                            sessions.append((name, begin, cursor))
                            remaining[name] -= length
                            heavy_pairs += penalty
                if any(not schedule[day] or schedule[day][0][0] != name for day, name in locks.items()):
                    continue
                score = (sum(remaining.values()), max(Fraction(remaining[s], goals[s]) for s in goals), heavy_pairs)
                session_count = sum(map(len, schedule.values()))
                if best is None or (score, session_count) < (best[0], best_session_count):
                    best = score, schedule, remaining
                    best_session_count = session_count
    if best is None:
        raise ValueError('จัดวิชาแรกตามที่ล็อกไว้ไม่ได้ ลองเพิ่มเวลา หรือลดจำนวนวันที่ล็อก')
    return best


def reply_text(text, save=None):
    if text.strip().lower() in ('เริ่ม', 'ช่วยเหลือ', 'help', 'ตัวอย่าง'):
        return HELP
    try:
        goals, heavy, free, locks, rest, threshold = parse(text)
        score, schedule, remaining = plan(goals, heavy, free, locks, rest, threshold)
    except ValueError as error:
        return f'{error}\n\n{HELP}'

    result = format_plan(goals, free, score, schedule, remaining)
    return save(result, free, schedule, goals, heavy, rest, threshold) if save else result


def clock(value):
    return f'{value // 60:02}:{value % 60:02}'


def format_plan(goals, free, score, schedule, remaining):
    output = ['ตารางอ่านหนังสือรายสัปดาห์']
    output.append('\nสรุป (นาที)')
    output += [f'{name} {goal-remaining[name]}/{goal} · ขาด {remaining[name]}' for name, goal in goals.items()]
    output.append(f'ขาดรวม {score[0]} นาที · กิจกรรมหนักติดกัน {score[2]} คู่')
    for day, sessions in schedule.items():
        if not sessions:
            output.append(f'\n{day} · ไม่มีช่วงอ่าน')
            continue
        timed = free[day][0]
        output.append(f'\n{day}')
        last = 0
        for name, start, end in sessions:
            if timed:
                output.append(f'{clock(start)}–{clock(end)} {name} ({end-start} นาที)')
            else:
                if start > last:
                    output.append(f'พัก {start-last} นาที')
                output.append(f'{name} {end-start} นาที')
            last = end
    report = '\n'.join(output)
    if len(report) > 1900:
        sections = ['\n'.join(output[:1])]
        for line in output[1:]:
            if len(sections[-1]) + len(line) + 1 > 1900:
                sections.append(line)
            else:
                sections[-1] += '\n' + line
        if len(sections) <= 5:
            return sections
        return 'ตารางยาวเกินกว่าจะส่งใน LINE ได้ ลองลดเวลาหรือจำนวนวิชา'
    return report


drafts = {}
form_lock = Lock()


THAILAND = timezone(timedelta(hours=7))


def week_start(now):
    day = now.astimezone(THAILAND).date()
    return day - timedelta(days=day.weekday())


def morning_message(sessions, timed):
    if not sessions:
        return 'วันนี้ไม่มีช่วงอ่านหนังสือ'
    if not timed:
        return 'วันนี้มีเวลาอ่านตามแผน แต่ยังไม่ได้ระบุเวลาเริ่ม–จบ พิมพ์ “ตาราง” เพื่อดูรายละเอียด'
    daily = 'ตารางอ่านหนังสือวันนี้\n' + '\n'.join(
        f'{clock(start)}–{clock(end)} {name}' for name, start, end in sessions
    )
    if len(daily) > 1900:
        return 'วันนี้มีช่วงอ่านหนังสือหลายช่วง พิมพ์ “ตาราง” เพื่อดูเวลาทั้งหมด'
    return daily


def session_message(name, start, end):
    return f'อีก 10 นาทีถึงเวลาอ่าน{name}\n{clock(start)}–{clock(end)} น.'


def reminders_for(monday, free, schedule, now, slots):
    for index, day in enumerate(DAYS):
        date = monday + timedelta(days=index)
        midnight = datetime.combine(date, time(), THAILAND)
        sessions = schedule[day]
        timed = free.get(day, (False, []))[0]
        morning = midnight + timedelta(hours=7)
        daily = morning_message(sessions, timed)
        if morning >= now:
            yield morning, morning + timedelta(minutes=5), panel(
                f'ตารางวัน{day}', f'{date:%d/%m} · 07:00 น.', daily.splitlines()[1:] or [daily],
                [('บันทึกการอ่าน', 'บันทึกการอ่าน'), ('เมนู', 'เมนู')],
            )
        if not timed:
            continue
        for slot, (name, start, end) in zip(slots[day], sessions):
            starts_at = midnight + timedelta(minutes=start)
            due_at = starts_at - timedelta(minutes=10)
            if due_at >= now:
                yield due_at, min(due_at + timedelta(minutes=5), starts_at), slot_actions(session_message(name, start, end), slot)


class ScheduleStore:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS plans (
                    user TEXT, week TEXT, report TEXT, PRIMARY KEY (user, week)
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id TEXT PRIMARY KEY, user TEXT, week TEXT,
                    due REAL, expires REAL, message TEXT
                );
                CREATE INDEX IF NOT EXISTS reminder_due ON reminders(due);
                CREATE TABLE IF NOT EXISTS study_slots (
                    id TEXT PRIMARY KEY, user TEXT, week TEXT, day INTEGER,
                    subject TEXT, start INTEGER, end INTEGER, timed INTEGER,
                    status TEXT DEFAULT 'planned', minutes INTEGER,
                    logged_at TEXT
                );
                CREATE INDEX IF NOT EXISTS slots_user_week ON study_slots(user, week);
                CREATE TABLE IF NOT EXISTS plan_settings (
                    user TEXT, week TEXT, revision TEXT, settings TEXT,
                    PRIMARY KEY (user, week)
                );
            """)
            if 'preview' not in {column[1] for column in db.execute('PRAGMA table_info(plans)')}:
                db.execute('ALTER TABLE plans ADD COLUMN preview TEXT')

    def latest_plan_for_preview(self, user, week=None):
        with closing(sqlite3.connect(self.path)) as db:
            if week is None:
                row = db.execute(
                    'SELECT week, preview FROM plans WHERE user = ? ORDER BY week DESC LIMIT 1', (user,)
                ).fetchone()
            else:
                row = db.execute(
                    'SELECT week, preview FROM plans WHERE user = ? AND week = ?',
                    (user, week.isoformat()),
                ).fetchone()
        if not row or row[1] is None:
            return None
        return datetime.fromisoformat(row[0]).replace(tzinfo=THAILAND), json.loads(row[1])

    def save(self, user, report, free, schedule, now, settings=None):
        monday = week_start(now)
        week = monday.isoformat()
        messages = [report] if isinstance(report, str) else list(report)
        sunday = monday + timedelta(days=6)
        prefix = f'สัปดาห์ {monday:%d/%m/%Y}–{sunday:%d/%m/%Y}\n'
        if any(schedule[day] and not free[day][0] for day in free):
            prefix += 'เตือนก่อนอ่านได้เฉพาะช่วงที่ระบุเวลาเริ่ม–จบ\n'
        messages[0] = prefix + messages[0]
        with closing(sqlite3.connect(self.path)) as db, db:
            preview = {day: (free.get(day, (False, []))[0], schedule[day]) for day in DAYS}
            db.execute('INSERT OR REPLACE INTO plans (user, week, report, preview) VALUES (?, ?, ?, ?)',
                       (user, week, json.dumps(messages, ensure_ascii=False),
                        json.dumps(preview, ensure_ascii=False)))
            db.execute(
                "DELETE FROM study_slots WHERE user = ? AND week = ? AND status = 'planned'",
                (user, week),
            )
            slots = {}
            for index, day in enumerate(DAYS):
                timed, sessions = preview[day]
                slots[day] = [uuid4().hex for _ in sessions]
                db.executemany(
                    'INSERT INTO study_slots (id, user, week, day, subject, start, end, timed) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    [(slot, user, week, index, name, start, end, timed)
                     for slot, (name, start, end) in zip(slots[day], sessions)],
                )
            db.execute('INSERT OR REPLACE INTO plan_settings VALUES (?, ?, ?, ?)',
                       (user, week, uuid4().hex, json.dumps(settings, ensure_ascii=False)))
            db.execute('DELETE FROM reminders WHERE user = ? AND week = ?', (user, week))
            db.executemany('INSERT INTO reminders VALUES (?, ?, ?, ?, ?, ?)', (
                (str(uuid4()), user, week, due.timestamp(), expiry.timestamp(), json.dumps(message, ensure_ascii=False))
                for due, expiry, message in reminders_for(monday, free, schedule, now, slots)
            ))
        return messages

    def read(self, user, now):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT report FROM plans WHERE user = ? AND week = ?',
                             (user, week_start(now).isoformat())).fetchone()
        return json.loads(row[0]) if row else []

    def clear(self, user):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM reminders WHERE user = ?', (user,))
            db.execute('DELETE FROM plans WHERE user = ?', (user,))
            db.execute("DELETE FROM study_slots WHERE user = ? AND status != 'read'", (user,))
            db.execute('DELETE FROM plan_settings WHERE user = ?', (user,))

    def settings(self, user, now):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                'SELECT revision, settings FROM plan_settings WHERE user = ? AND week = ?',
                (user, week_start(now).isoformat()),
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else (None, None)

    def pending_slots(self, user, now, day):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT id, subject, start, end, timed FROM study_slots "
                "WHERE user = ? AND week = ? AND day = ? AND status = 'planned' ORDER BY start",
                (user, week_start(now).isoformat(), day),
            ).fetchall()

    def slot(self, user, slot_id, now):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                'SELECT subject, day, status FROM study_slots WHERE user = ? AND id = ? AND week = ?',
                (user, slot_id, week_start(now).isoformat()),
            ).fetchone()

    def record(self, user, slot_id, now, status, minutes):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(
                'UPDATE study_slots SET status = ?, minutes = ?, logged_at = ? '
                "WHERE user = ? AND id = ? AND week = ? AND status = 'planned'",
                (status, minutes, now.isoformat(), user, slot_id, week_start(now).isoformat()),
            ).rowcount == 1

    def skipped_periods(self, user, now):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT day, start, end FROM study_slots WHERE user = ? AND week = ? "
                "AND status = 'skipped' AND timed = 1",
                (user, week_start(now).isoformat()),
            ).fetchall()

    def progress(self, user, now):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT day, subject, minutes FROM study_slots "
                "WHERE user = ? AND week = ? AND status = 'read' ORDER BY logged_at",
                (user, week_start(now).isoformat()),
            ).fetchall()

    def due(self, now):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM reminders WHERE expires <= ?', (now.timestamp(),))
            return db.execute(
                'SELECT id FROM reminders WHERE due <= ? ORDER BY due', (now.timestamp(),)
            ).fetchall()

    def deliver(self, reminder_id, token, now):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                'SELECT user, message FROM reminders WHERE id = ? AND expires > ?',
                (reminder_id, now.timestamp())
            ).fetchone()
            if not row:
                return
            user, message = row
            # Older queued entries contain plain text.
            messages = json.loads(message) if message.startswith('[{') else question(message)
            actions = messages[0].get('quickReply', {}).get('items', [])
            for item in actions:
                action = item['action']
                command = action.get('data', action.get('text', ''))
                if action.get('type') == 'message' and action.get('label') != command:
                    item['action'] = tap_action(action['label'], command)
                if command.startswith('อ่านแล้ว '):
                    slot_id = command.split(' ', 1)[1]
                    row = db.execute('SELECT status FROM study_slots WHERE user = ? AND id = ?',
                                     (user, slot_id)).fetchone()
                    if row is None or row[0] != 'planned':
                        db.execute('DELETE FROM reminders WHERE id = ?', (reminder_id,))
                        return
            request = Request('https://api.line.me/v2/bot/message/push',
                              data=json.dumps({'to': user, 'messages': messages}).encode(),
                              headers={'Authorization': f'Bearer {token}',
                                       'Content-Type': 'application/json',
                                       'X-Line-Retry-Key': reminder_id})
            try:
                with urlopen(request, timeout=5):
                    pass
            except HTTPError as error:
                if error.code != 409 or not error.headers.get('x-line-accepted-request-id'):
                    return
            except OSError:
                return
            db.execute('DELETE FROM reminders WHERE id = ?', (reminder_id,))


def reminder_worker(store, token, stop):
    while not stop.is_set():
        try:
            for (reminder_id,) in store.due(datetime.now(THAILAND)):
                if stop.is_set():
                    return
                with form_lock:
                    store.deliver(reminder_id, token, datetime.now(THAILAND))
        except sqlite3.Error as error:
            print(f'Reminder storage failed ({type(error).__name__})', file=sys.stderr)
        stop.wait(10)


def question(text, *labels):
    message = {'type': 'text', 'text': text}
    if labels:
        message['quickReply'] = {'items': [
            {'type': 'action', 'action': {'type': 'message', 'label': label, 'text': label}}
            for label in labels]}
    return [message]


DAY_PREVIEW = 'ทดสอบแจ้งเตือนตามวัน'
TIME_PREVIEW = 'ทดสอบแจ้งเตือนตามเวลา'


def card_text(text, size='sm', color='#493126', bold=False):
    return {'type': 'text', 'text': text, 'size': size, 'color': color,
            'weight': 'bold' if bold else 'regular', 'wrap': True}


def card_box(contents, color, spacing='md'):
    return {'type': 'box', 'layout': 'vertical', 'contents': contents,
            'backgroundColor': color, 'spacing': spacing, 'paddingAll': '16px'}


def card_button(label, command, primary=False):
    return {'type': 'button', 'style': 'primary' if primary else 'secondary',
            'color': '#A94516' if primary else '#FFF0D7', 'height': 'sm',
            'action': {'type': 'message', 'label': label, 'text': command}}


def card(title, subtitle, rows):
    return {'type': 'bubble',
            'header': card_box([card_text(title, 'xl', bold=True), card_text(subtitle)], '#FFD781'),
            'body': card_box(rows, '#FFFAEF')}


def card_message(alt, *cards):
    contents = cards[0] if len(cards) == 1 else {'type': 'carousel', 'contents': list(cards)}
    return [{'type': 'flex', 'altText': alt, 'contents': contents}]


def panel(title, subtitle, lines, actions=()):
    lines = lines or ['ไม่มีข้อมูล']
    if len(lines) > 18 or sum(map(len, lines)) > 1500:
        messages = question('\n'.join([title, subtitle, *lines]))
    else:
        messages = card_message(
            f'{title} · {subtitle}',
            card(title, subtitle, [card_text(line) for line in lines]),
        )
    return add_quick_actions(messages, actions) if actions else messages


def menu():
    entries = (
        ('เริ่มจัดแผนสัปดาห์นี้', 'เริ่มจัดแผนสัปดาห์นี้', 'กรอกข้อมูลเพื่อสร้างแผน (พิมพ์ “เริ่ม” หรือ “เริ่มจัดตาราง” ได้ด้วย)'),
        ('ตาราง', 'ตาราง', 'ดูตารางสัปดาห์นี้แบบการ์ด หรือพิมพ์ “ตารางแบบข้อความ” เพื่อดูตารางเต็ม'),
        ('บันทึกการอ่าน', 'บันทึกการอ่าน', 'เลือกช่วง แล้วกดอ่านแล้วหรือข้ามรอบนี้'),
        ('สรุปทั้งสัปดาห์', 'สรุปทั้งสัปดาห์', 'ดูนาทีที่อ่านจริง แยกตามวันและวิชา'),
        ('จัดแผนใหม่', 'จัดตารางใหม่จากเวลาที่เหลือ', 'ใช้เป้าหมายเดิมและเวลาอ่านจริงคำนวณแผนใหม่'),
        ('ตารางตัวอย่าง', 'ลองใช้ตารางตัวอย่าง', 'เปิดตารางสำหรับสาธิตการแจ้งเตือน'),
        ('ออกจากโหมดสาธิต', 'ออกจากโหมดสาธิต', 'กลับไปใช้ตารางจริงในการทดสอบแจ้งเตือน'),
        ('เคลียร์ตาราง', 'เคลียร์ตาราง', 'ขอยืนยันก่อนลบตารางและยกเลิกการเตือน'),
        ('ทดสอบตามวัน', DAY_PREVIEW, 'เลือกวันเพื่อดูตัวอย่างข้อความ 07:00 น.'),
        ('ทดสอบตามเวลา', TIME_PREVIEW, 'ดูตัวอย่างข้อความเตือนก่อนอ่าน 10 นาที'),
        ('ช่วยเหลือ', 'ช่วยเหลือ', 'ดูตัวอย่างกรอกแบบข้อความ (ใช้ “help” หรือ “ตัวอย่าง” ได้ด้วย)'),
    )
    alt = 'คำสั่งทั้งหมด\n' + '\n'.join(
        f'{command} — {description}' for _, command, description in entries
    )
    groups = (
        ('จัดตารางอ่าน', 'สร้างแผน ดูตาราง หรือจัดใหม่', (0, 1, 4)),
        ('บันทึกและสรุป', 'ดูเวลาที่อ่านจริงและจัดการตาราง', (2, 3, 7, 10)),
        ('สาธิตการเตือน', 'ลองตารางตัวอย่างแล้วกดทดสอบ', (5, 8, 9, 6)),
    )
    cards = []
    for title, caption, indexes in groups:
        buttons = [card_button(entries[i][0], entries[i][1], primary=offset == 0)
                   for offset, i in enumerate(indexes)]
        cards.append(card(title, caption, buttons))
    return card_message(alt, *cards)


def preview_reminder(store, user, command, now):
    saved = (demo_plan(now) if user in demo_users else store.latest_plan_for_preview(user))
    if saved is None:
        return question('ยังไม่มีข้อมูลสำหรับทดสอบ กรุณาสร้างตารางก่อน', 'เริ่มจัดแผนสัปดาห์นี้')
    monday, days = saved
    if command == DAY_PREVIEW:
        return with_actions('เลือกวันที่ต้องการจำลองข้อความตอน 07:00 น.',
                            [(day, f'{DAY_PREVIEW} {day}') for day in DAYS])
    if command.startswith(DAY_PREVIEW + ' '):
        day = command[len(DAY_PREVIEW):].strip().removeprefix('วัน')
        if day not in DAYS:
            return preview_reminder(store, user, DAY_PREVIEW, now)
        timed, sessions = days[day]
        return question(f'ตัวอย่างแจ้งเตือน · วัน{day} 07:00 น.\n\n' + morning_message(sessions, timed), 'เมนู')

    entries = [
        (monday + timedelta(days=index, minutes=start), name, start, end)
        for index, day in enumerate(DAYS)
        for timed, sessions in [days[day]] if timed
        for name, start, end in sessions
    ]
    if not entries:
        return question('ตารางล่าสุดไม่มีช่วงที่ระบุเวลาเริ่ม–จบ จึงยังทดสอบเตือนก่อนอ่านไม่ได้', 'เมนู')
    starts_at, name, start, end = next((entry for entry in entries if entry[0] >= now), entries[-1])
    simulated = starts_at - timedelta(minutes=10)
    return question(
        f'ตัวอย่างแจ้งเตือน · วัน{DAYS[simulated.weekday()]} {simulated:%H:%M} น.\n\n'
        + session_message(name, start, end), 'เมนู'
    )


demo_users = set()
study_drafts = {}
REPLAN = 'จัดตารางใหม่จากเวลาที่เหลือ'


def tap_action(label, command):
    if label == command:
        return {'type': 'message', 'label': label, 'text': command}
    return {'type': 'postback', 'label': label, 'data': command, 'displayText': label}


def add_quick_actions(messages, actions):
    messages[-1]['quickReply'] = {'items': [
        {'type': 'action', 'action': tap_action(label, command)}
        for label, command in actions
    ]}
    return messages


def with_actions(text, actions):
    return add_quick_actions(question(text), actions)


def slot_actions(text, slot_id):
    return panel('ช่วงอ่านหนังสือ', 'บันทึกเมื่ออ่านจบ หรือข้ามหากไม่สะดวก', text.splitlines(), [
        ('อ่านแล้ว', f'อ่านแล้ว {slot_id}'),
        ('ข้ามรอบนี้', f'ข้ามรอบนี้ {slot_id}'),
    ])


def demo_plan(now):
    monday = datetime.combine(week_start(now), time(), THAILAND)
    days = {day: (True, []) for day in DAYS}
    days.update({
        'จันทร์': (True, [('คณิต', 1140, 1185), ('อังกฤษ', 1195, 1225)]),
        'พุธ': (True, [('ฟิสิกส์', 1080, 1125)]),
        'ศุกร์': (True, [('เคมี', 1170, 1210)]),
    })
    return monday, days


def schedule_cards(store, user, now):
    saved = store.latest_plan_for_preview(user, week_start(now))
    if saved is None:
        return None
    monday, days = saved
    cards = []
    for index, day in enumerate(DAYS):
        timed, sessions = days[day]
        if not sessions:
            continue
        date = monday + timedelta(days=index)
        subtitle = f'{date:%d/%m} · รวม {sum(end - start for _, start, end in sessions)} นาที'
        if len(sessions) <= 12:
            rows = [
                card_text(f'{clock(start)}–{clock(end)}  {subject}' if timed
                          else f'{subject} · {end - start} นาที')
                for subject, start, end in sessions
            ]
        else:
            rows = [card_text('วันนี้มีหลายช่วง แตะ “ดูตารางเต็ม” เพื่อดูเวลาทั้งหมด')]
        cards.append(card(f'วัน{day}', subtitle, rows))
    if not cards:
        cards = [card('ตารางสัปดาห์นี้', f'{monday:%d/%m}–{monday + timedelta(days=6):%d/%m}',
                      [card_text('ไม่มีช่วงอ่านในตาราง')])]
    return add_quick_actions(card_message('ตารางอ่านหนังสือสัปดาห์นี้', *cards),
                             [('ดูตารางเต็ม', 'ตารางแบบข้อความ'),
                              ('บันทึกการอ่าน', 'บันทึกการอ่าน'), ('เมนู', 'เมนู')])


def weekly_progress(store, user, now):
    totals = [Counter() for _ in DAYS]
    for day, subject, minutes in store.progress(user, now):
        totals[day][subject] += minutes
    monday = week_start(now)
    total = sum(sum(day.values()) for day in totals)
    if all(len(day) <= 10 for day in totals):
        cards = []
        for first, last, title in ((0, 4, 'จันทร์–พฤหัสบดี'), (4, 7, 'ศุกร์–อาทิตย์')):
            rows = []
            for index in range(first, last):
                day_title = f'{DAYS[index]} · {sum(totals[index].values())} นาที'
                details = ' • '.join(f'{subject} {minutes} นาที' for subject, minutes in totals[index].items())
                rows.extend([card_text(day_title, bold=True),
                             card_text(details or 'ยังไม่มีบันทึก', 'xs', '#76584B')])
                if index + 1 < last:
                    rows.append({'type': 'separator', 'color': '#EBD4B4'})
            subtitle = f'{monday:%d/%m}–{monday + timedelta(days=6):%d/%m} · อ่านจริงรวม {total} นาที'
            cards.append(card(title, subtitle, rows))
        messages = card_message(f'สรุปทั้งสัปดาห์ · อ่านจริงรวม {total} นาที', *cards)
        messages[0]['quickReply'] = question('', 'บันทึกการอ่าน', 'เมนู')[0]['quickReply']
        return messages
    lines = [f'สรุปทั้งสัปดาห์ {monday:%d/%m}–{monday + timedelta(days=6):%d/%m/%Y}',
             f'บันทึกอ่านจริงรวม {total} นาที']
    for index, day in enumerate(DAYS):
        lines.append(f'\nวัน{day} {(monday + timedelta(days=index)):%d/%m}')
        lines.extend(f'{subject} {minutes} นาที' for subject, minutes in totals[index].items())
        if not totals[index]:
            lines.append('ยังไม่มีบันทึกการอ่าน')
    parts = ['']
    for line in lines:
        if len(parts[-1]) + len(line) > 1899:
            parts.append('')
        parts[-1] = (parts[-1] + '\n' + line).lstrip('\n')
    if len(parts) > 5:
        compact = [f'วัน{day} {sum(totals[i].values())} นาที' for i, day in enumerate(DAYS)]
        return question('\n'.join(lines[:2] + compact), 'เมนู')
    return [message for part in parts for message in question(part)]


def slot_picker(store, user, now, day, page):
    slots = store.pending_slots(user, now, day)
    batch = slots[page * 8:(page + 1) * 8]
    if not batch and page:
        return slot_picker(store, user, now, day, 0)
    lines = [f'เลือกช่วงของวัน{DAYS[day]}']
    actions = []
    for number, (slot_id, name, start, end, timed) in enumerate(batch, start=page * 8 + 1):
        when = f'{clock(start)}–{clock(end)}' if timed else f'{end - start} นาที'
        lines.append(f'{number}. {name} · {when}')
        actions.append((f'ช่วงที่ {number}', f'เลือกช่วง {slot_id}'))
    if not batch:
        lines.append('ไม่มีช่วงที่รอบันทึก')
    if page:
        actions.append(('หน้าก่อน', f'บันทึกวัน {day} {page - 1}'))
    if len(slots) > (page + 1) * 8:
        actions.append(('หน้าถัดไป', f'บันทึกวัน {day} {page + 1}'))
    actions.append(('เลือกวันอื่น', 'บันทึกการอ่าน'))
    return panel('บันทึกการอ่าน', lines[0], lines[1:], actions)


def make_replan(store, user, now, settings):
    credited = Counter()
    for _, subject, minutes in store.progress(user, now):
        credited[subject] += minutes
    goals = {name: target - credited[name] for name, target in settings['goals'].items()
             if target > credited[name]}
    free = {}
    today = now.weekday()
    earliest = now.hour * 60 + now.minute + 2
    for index, day in enumerate(DAYS):
        if index < today or day not in settings['free']:
            continue
        timed, periods = settings['free'][day]
        if index == today:
            if not timed:
                continue
            periods = [(max(earliest, start), end) for start, end in periods if end > earliest]
        free[day] = timed, periods
    for day, start, end in store.skipped_periods(user, now):
        name = DAYS[day]
        if name in free and free[name][0]:
            free[name] = True, [
                piece for a, b in free[name][1]
                for piece in ([(a, b)] if b <= start or a >= end else
                              [(x, y) for x, y in ((a, start), (end, b)) if x < y])
            ]
    if goals:
        score, schedule, remaining = plan(goals, set(settings['heavy']), free, {},
                                          settings['rest'], settings['threshold'])
        report = format_plan(goals, free, score, schedule, remaining)
    else:
        schedule = dict.fromkeys(DAYS, ())
        report = 'อ่านครบเป้าหมายแล้ว ไม่มีช่วงที่ต้องจัดเพิ่ม'
    return report, free, schedule


def study_command(store, user, text, now):
    if text == 'ลองใช้ตารางตัวอย่าง':
        demo_users.add(user)
        return with_actions(
            'เปิดโหมดสาธิตแล้ว\nจันทร์ 19:00 คณิต และ 19:55 อังกฤษ\n'
            'พุธ 18:00 ฟิสิกส์ · ศุกร์ 19:30 เคมี',
            [('ทดสอบตามวัน', DAY_PREVIEW), ('ทดสอบตามเวลา', TIME_PREVIEW),
             ('ออกจากโหมดสาธิต', 'ออกจากโหมดสาธิต')],
        )
    if text == 'ออกจากโหมดสาธิต':
        demo_users.discard(user)
        return question('กลับมาใช้ตารางจริงในการทดสอบแจ้งเตือนแล้ว', 'เมนู')
    if text == 'เคลียร์ตาราง':
        study_drafts[user] = ('clear', now + timedelta(minutes=10))
        return panel('เคลียร์ตาราง', 'ยืนยันการลบตารางทุกสัปดาห์',
                     ['รายการแจ้งเตือนที่รอส่งจะถูกยกเลิก', 'ยังดูประวัติที่อ่านจริงได้ในสรุปทั้งสัปดาห์'],
                     [('ยืนยันลบ', 'ยืนยันลบ'), ('ยกเลิก', 'ยกเลิก')])
    if text == 'ยกเลิก':
        study_drafts.pop(user, None)
        return question('ยกเลิกแล้ว', 'เมนู')
    if text == 'สรุปทั้งสัปดาห์':
        return weekly_progress(store, user, now)
    if text == 'บันทึกการอ่าน' or text in ('อ่านแล้ว', 'ข้ามรอบนี้'):
        return panel('บันทึกการอ่าน', 'เลือกวันที่อ่านหนังสือ', ['จากนั้นเลือกช่วงที่จะบันทึก'], [
            (day, f'บันทึกวัน {index} 0') for index, day in enumerate(DAYS)
        ])
    if match := re.fullmatch(r'บันทึกวัน ([0-6]) ([0-9]{1,3})', text):
        return slot_picker(store, user, now, int(match[1]), int(match[2]))
    if match := re.fullmatch(r'(เลือกช่วง|อ่านแล้ว|ข้ามรอบนี้) ([a-f0-9]{32})', text):
        action, slot_id = match.groups()
        slot = store.slot(user, slot_id, now)
        if not slot or slot[2] != 'planned':
            return question('ช่วงนี้ถูกบันทึกแล้ว หรือไม่อยู่ในแผนปัจจุบัน', 'บันทึกการอ่าน')
        subject, day, _ = slot
        if action == 'เลือกช่วง':
            return slot_actions(f'{subject} · วัน{DAYS[day]}', slot_id)
        if action == 'ข้ามรอบนี้':
            store.record(user, slot_id, now, 'skipped', 0)
            study_drafts.pop(user, None)
            return with_actions(f'บันทึกว่าข้ามรอบ{subject}แล้ว',
                                [('จัดแผนใหม่', REPLAN), ('เมนู', 'เมนู')])
        if day > now.weekday():
            return question('บันทึกอ่านจริงได้สำหรับวันนี้หรือวันที่ผ่านมา', 'บันทึกการอ่าน')
        study_drafts[user] = ('minutes', slot_id)
        return question(f'อ่าน{subject}จริงกี่นาที? พิมพ์จำนวนเต็ม เช่น 25\nระบบจะบันทึกในวันที่อ่านที่คุณเลือก',
                        'ยกเลิก')
    if text == REPLAN or text == 'จัดแผนใหม่':
        revision, settings = store.settings(user, now)
        if not settings:
            return question('กรุณาสร้างตารางสัปดาห์นี้ก่อนจัดแผนใหม่', 'เริ่มจัดแผนสัปดาห์นี้')
        draft = make_replan(store, user, now, settings)
        study_drafts[user] = ('replan', revision, draft, store.progress(user, now),
                              store.skipped_periods(user, now))
        report = draft[0] if isinstance(draft[0], list) else [draft[0]]
        replies = [{'type': 'text', 'text': message} for message in report]
        replies[0]['text'] = 'ตัวอย่างแผนใหม่สำหรับเวลาที่เหลือ\n\n' + replies[0]['text']
        replies[-1]['quickReply'] = question('', 'ยืนยันแผนใหม่', 'ยกเลิก')[0]['quickReply']
        return replies
    pending = study_drafts.get(user)
    if text == 'ยืนยันลบ':
        if not pending or pending[0] != 'clear' or now >= pending[1]:
            return question('กรุณาพิมพ์ “เคลียร์ตาราง” เพื่อขอยืนยันอีกครั้ง')
        store.clear(user)
        drafts.pop(user, None)
        study_drafts.pop(user, None)
        return question('ลบตารางทั้งหมดและยกเลิกการเตือนแล้ว ประวัติที่อ่านจริงยังดูได้ในสรุป',
                        'เริ่มจัดแผนสัปดาห์นี้')
    if text == 'ยืนยันแผนใหม่':
        revision, settings = store.settings(user, now)
        if not pending or pending[0] != 'replan' or revision != pending[1]:
            return question('กรุณาขอดูแผนใหม่ก่อนยืนยัน')
        report, free, schedule = pending[2]
        today = DAYS[now.weekday()]
        first_today = next(iter(schedule[today]), None)
        if (store.progress(user, now) != pending[3] or store.skipped_periods(user, now) != pending[4]
                or (first_today and first_today[1] <= now.hour * 60 + now.minute)):
            return study_command(store, user, REPLAN, now)
        store.save(user, report, free, schedule, now, settings)
        study_drafts.pop(user, None)
        return question('บันทึกแผนใหม่และอัปเดตการเตือนแล้ว', 'ตาราง', 'สรุปทั้งสัปดาห์')
    if pending and pending[0] == 'minutes':
        if not re.fullmatch(r'[0-9]{1,4}', text) or not 1 <= int(text) <= 1440:
            if not re.fullmatch(r'[0-9.]+', text):
                return None
            return question('กรอกจำนวนนาทีเต็มตั้งแต่ 1 ถึง 1440', 'ยกเลิก')
        slot_id = pending[1]
        study_drafts.pop(user, None)
        if store.record(user, slot_id, now, 'read', int(text)):
            return question(f'บันทึกเวลาอ่านจริง {text} นาทีแล้ว', 'สรุปทั้งสัปดาห์')
        return question('ช่วงนี้ถูกบันทึกแล้ว หรือไม่อยู่ในแผนปัจจุบัน', 'บันทึกการอ่าน')
    return None


def form(user, text, store=None, now=None):
    text = text.strip()
    now = (now or datetime.now(THAILAND)).astimezone(THAILAND)
    if text == 'เมนู':
        return menu()
    if text.lower() in ('ช่วยเหลือ', 'help', 'ตัวอย่าง'):
        return question(HELP, 'เมนู')
    if store and user:
        if text in (DAY_PREVIEW, TIME_PREVIEW) or text.startswith(DAY_PREVIEW + ' '):
            return preview_reminder(store, user, text, now)
        response = study_command(store, user, text, now)
        if response is not None:
            return response
        if text in ('ตาราง', 'ตารางแบบข้อความ'):
            if text == 'ตาราง' and (cards := schedule_cards(store, user, now)):
                return cards
            saved = store.read(user, now)
            if saved:
                return [{'type': 'text', 'text': message} for message in saved]
            return question('สัปดาห์นี้ยังไม่มีตารางอ่านหนังสือ', 'เริ่มจัดแผนสัปดาห์นี้')

    def save(result, free, schedule, goals, heavy, rest, threshold):
        settings = {'goals': goals, 'heavy': sorted(heavy), 'free': free,
                    'rest': rest, 'threshold': threshold}
        if store and user:
            messages = store.save(user, result, free, schedule, now, settings)
            study_drafts.pop(user, None)
            return messages
        return result
    if text in ('เริ่มจัดแผนสัปดาห์นี้', 'เริ่ม', 'เริ่มจัดตาราง') and user:
        study_drafts.pop(user, None)
        drafts[user] = {'step': 'subject', 'goals': {}, 'times': {}}
    d = drafts.get(user)
    if not d or '\n' in text:
        result = reply_text(text, save)
        return [{'type': 'text', 'text': s} for s in (result if isinstance(result, list) else [result])]
    step = d['step']
    if text in ('เริ่มจัดแผนสัปดาห์นี้','เริ่ม','เริ่มจัดตาราง','เพิ่มวิชา'):
        d['step'] = 'subject'
        return panel('เลือกวิชา', 'จัดแผนสัปดาห์นี้ · 1/3',
                     ['แตะชื่อวิชาด้านล่าง หรือพิมพ์ชื่อวิชาเอง'],
                     [(subject, subject) for subject in ('คณิต', 'ฟิสิกส์', 'อังกฤษ', 'ไทย', 'เคมี', 'ชีวะ')])
    if step == 'subject':
        if not 1 <= len(text) <= 30:
            return question('พิมพ์ชื่อวิชา 1–30 ตัวอักษร')
        d.update(name=text, step='amount')
        return question(f'สัปดาห์นี้ต้องการอ่าน{text}กี่นาที? พิมพ์จำนวนเต็ม เช่น 90')
    if step == 'amount':
        if not re.fullmatch(r'[0-9]{1,5}', text) or not 1 <= int(text) <= 10080:
            return question('กรอกเวลาเป็นจำนวนนาทีเต็มตั้งแต่ 1 ถึง 10080 เช่น 90')
        d.update(minutes=int(text), step='level')
        return question('วิชานี้หนักหรือเบา?', 'หนัก', 'เบา')
    if step == 'level':
        if text not in ('หนัก','เบา'):
            return question('เลือกระดับ','หนัก','เบา')
        d['goals'][d['name']] = (d['minutes'],text)
        d['step']='subjects'
        return question(f"บันทึก {d['name']} {d['minutes']} นาที ({text})",'เพิ่มวิชา','เลือกวัน')
    if text == 'เลือกวัน' or (step=='range' and text=='บันทึกวันนี้'):
        d['step']='days'
        return panel('เลือกวันว่าง', 'จัดแผนสัปดาห์นี้ · 2/3',
                     ['แตะวันแล้วกรอกเวลาเริ่มและสิ้นสุด', 'เว้นวันที่ไม่ว่าง แล้วแตะ “ดูสรุป” เมื่อกรอกครบ'],
                     [(day, day) for day in DAYS] + [('ดูสรุป', 'ดูสรุป')])
    if step=='days' and text in DAYS:
        d.update(day=text,step='range')
        return question(f'วัน{text} ว่างช่วงไหน? พิมพ์เวลา เช่น 09:00–11:00','วันนี้ไม่ว่าง')
    if step=='range':
        periods=d['times'].setdefault(d['day'],[])
        if text=='วันนี้ไม่ว่าง':
            periods.clear()
            d['step']='days'
            return question('บันทึกว่าวันนี้ไม่ว่าง เลือกวันต่อไป','ดูสรุป',*DAYS)
        if text=='เพิ่มอีกช่วง':
            return question('พิมพ์เวลาเริ่ม–จบ เช่น 19:00–21:00')
        try:
            a,b=interval(text)
            if any(a<y and b>x for x,y in periods):
                raise ValueError('ช่วงเวลาซ้อนกัน กรุณากรอกใหม่')
        except ValueError as error:
            return question(str(error),'เพิ่มอีกช่วง','บันทึกวันนี้')
        periods.append((a,b))
        periods.sort()
        return question(f"บันทึกวัน{d['day']} แล้ว {len(periods)} ช่วง",'เพิ่มอีกช่วง','บันทึกวันนี้')
    if text=='ดูสรุป' and d['goals']:
        d['step']='review'
        lines=[f'{s} {m} นาที ({level})' for s,(m,level) in d['goals'].items()]
        for day, periods in d['times'].items():
            lines.append(day+' '+(', '.join(f'{a//60:02}:{a%60:02}–{b//60:02}:{b%60:02}' for a,b in periods) or 'ไม่ว่าง'))
        return panel('ตรวจแผนก่อนสร้าง', 'จัดแผนสัปดาห์นี้ · 3/3', lines,
                     [('สร้างตาราง', 'สร้างตาราง'), ('เพิ่มวิชา', 'เพิ่มวิชา'), ('เลือกวัน', 'เลือกวัน')])
    if step=='review' and text=='สร้างตาราง':
        goals={s:m for s,(m,_) in d['goals'].items()}
        heavy={s for s,(_,level) in d['goals'].items() if level=='หนัก'}
        free={day:(True,periods) for day,periods in d['times'].items()}
        score, schedule, remaining = plan(goals, heavy, free, {}, 10, 20)
        result = save(format_plan(goals, free, score, schedule, remaining), free, schedule, goals, heavy, 10, 20)
        del drafts[user]
        return [{'type':'text','text':s} for s in (result if isinstance(result,list) else [result])]
    return question('เลือกขั้นตอนถัดไป','เพิ่มวิชา','เลือกวัน','ดูสรุป')


def send_replies(events, token, store):
    for event in events:
        if not isinstance(event, dict):
            continue
        reply_token = event.get('replyToken')
        if not isinstance(reply_token, str) or not reply_token:
            continue
        event_type = event.get('type')
        if event_type == 'follow':
            messages = panel('เริ่มวางแผนอ่านหนังสือ', 'เลือกวิชา ตั้งเป้าหมาย และใส่เวลาว่างของคุณ',
                             ['เลือก “เริ่มจัดแผน” เพื่อทำทีละขั้น หรือเปิดเมนูเพื่อดูคำสั่งทั้งหมด'],
                             [('เริ่มจัดแผน', 'เริ่มจัดแผนสัปดาห์นี้'), ('เมนู', 'เมนู')])
        elif event_type in ('message', 'postback'):
            source = event.get('source', {})
            user = source.get('userId') if source.get('type') == 'user' else None
            if event_type == 'postback':
                action = event.get('postback', {})
                command = action.get('data') if user and isinstance(action, dict) else None
            else:
                message = event.get('message', {})
                command = message.get('text') if isinstance(message, dict) and message.get('type') == 'text' else None
            if not isinstance(command, str):
                continue
            with form_lock:
                messages = form(user, command, store)
        else:
            continue
        body = json.dumps({'replyToken': reply_token,
                           'messages': messages}).encode()
        request = Request('https://api.line.me/v2/bot/message/reply', data=body,
                          headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=8):
                pass
        except OSError as error:
            print(f'LINE reply failed ({getattr(error, "code", type(error).__name__)})', file=sys.stderr)


def serve(secret, token, port):
    store = ScheduleStore(os.getenv('STUDY_DB_PATH', 'study_schedules.sqlite3'))
    with ThreadPoolExecutor(max_workers=4) as workers:
        class Webhook(BaseHTTPRequestHandler):
            def do_GET(self):
                self.respond(200 if self.path == '/health' else 404)

            def respond(self, status):
                self.send_response(status)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_POST(self):
                if self.path != '/webhook':
                    self.respond(404)
                    return
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    self.respond(400)
                    return
                if not 0 < length <= 1048576:
                    self.respond(413)
                    return
                raw = self.rfile.read(length)
                expected = base64.b64encode(hmac.digest(secret.encode(), raw, hashlib.sha256))
                supplied = self.headers.get('x-line-signature', '').encode()
                if not hmac.compare_digest(expected, supplied):
                    self.respond(401)
                    return
                try:
                    events = json.loads(raw)['events']
                    if not isinstance(events, list):
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    self.respond(400)
                    return
                if events:
                    workers.submit(send_replies, events, token, store)
                self.respond(200)

        with ThreadingHTTPServer(('0.0.0.0', port), Webhook) as server:
            stop = Event()
            reminders = Thread(target=reminder_worker, args=(store, token, stop), daemon=True)
            reminders.start()
            try:
                server.serve_forever()
            finally:
                stop.set()
                reminders.join()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--stdin', action='store_true')
    args = parser.parse_args()
    if args.demo or args.stdin:
        result = reply_text(EXAMPLE if args.demo else sys.stdin.read())
        print('\n\n'.join(result) if isinstance(result, list) else result)
    else:
        secret, token = os.getenv('LINE_CHANNEL_SECRET'), os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
        if not secret or not token:
            parser.error('Set LINE_CHANNEL_SECRET and LINE_CHANNEL_ACCESS_TOKEN, or run --demo')
        serve(secret, token, int(os.getenv('PORT', '8000')))
