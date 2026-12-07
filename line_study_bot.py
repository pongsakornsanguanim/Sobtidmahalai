"""LINE study planner. Run with --demo to try it without a LINE account."""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def reply_text(text):
    if text.strip().lower() in ('เริ่ม', 'ช่วยเหลือ', 'help', 'ตัวอย่าง'):
        return HELP
    try:
        goals, heavy, free, locks, rest, threshold = parse(text)
        score, schedule, remaining = plan(goals, heavy, free, locks, rest, threshold)
    except ValueError as error:
        return f'{error}\n\n{HELP}'

    return format_plan(goals, free, score, schedule, remaining)


def format_plan(goals, free, score, schedule, remaining):
    def clock(value):
        return f'{value // 60:02}:{value % 60:02}'

    output = ['ตารางอ่านหนังสือรายสัปดาห์']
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
    output.append('\nสรุป (นาที)')
    output += [f'{name} {goal-remaining[name]}/{goal} · ขาด {remaining[name]}' for name, goal in goals.items()]
    output.append(f'ขาดรวม {score[0]} นาที · กิจกรรมหนักติดกัน {score[2]} คู่')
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
from threading import Lock
form_lock = Lock()


def question(text, *labels):
    message = {'type': 'text', 'text': text}
    if labels:
        message['quickReply'] = {'items': [
            {'type': 'action', 'action': {'type': 'message', 'label': label, 'text': label}}
            for label in labels]}
    return [message]


def form(user, text):
    text = text.strip()
    if text in ('สร้างตาราง', 'เริ่ม', 'เริ่มจัดตาราง') and user:
        drafts[user] = {'step': 'subject', 'goals': {}, 'times': {}}
    d = drafts.get(user)
    if not d or '\n' in text:
        result = reply_text(text)
        return [{'type': 'text', 'text': s} for s in (result if isinstance(result, list) else [result])]
    step = d['step']
    if text in ('สร้างตาราง','เริ่ม','เริ่มจัดตาราง','เพิ่มวิชา'):
        d['step'] = 'subject'
        return question('เลือกหรือพิมพ์ชื่อวิชา', 'คณิต', 'ฟิสิกส์', 'อังกฤษ', 'ไทย', 'เคมี', 'ชีวะ')
    if step == 'subject':
        if not 1 <= len(text) <= 30:
            return question('พิมพ์ชื่อวิชา 1–30 ตัวอักษร')
        d.update(name=text, step='amount')
        return question(f'{text} ตั้งเป้าเท่าไรต่อสัปดาห์? พิมพ์จำนวนหรือกดเลือก', '1', '2', '3', '4', '5', '30', '60', '90')
    if step == 'amount':
        if not re.fullmatch(r'\d{1,5}(?:\.\d{1,2})?',text) or Fraction(text)<=0:
            return question('กรอกจำนวนมากกว่า 0 เช่น 1.5 หรือ 90')
        d.update(amount=text,step='unit')
        return question('เลือกหน่วย','ชั่วโมง','นาที')
    if step == 'unit':
        if text not in ('ชั่วโมง','นาที'):
            return question('เลือกหน่วย','ชั่วโมง','นาที')
        minutes = Fraction(d['amount']) * (60 if text=='ชั่วโมง' else 1)
        if minutes.denominator != 1 or minutes > 10080:
            d['step']='amount'
            return question('กรอกจำนวนใหม่ให้แปลงเป็นนาทีเต็มภายในหนึ่งสัปดาห์')
        d.update(minutes=int(minutes),step='level')
        return question('กิจกรรมนี้หนักหรือเบา?', 'หนัก','เบา')
    if step == 'level':
        if text not in ('หนัก','เบา'):
            return question('เลือกระดับ','หนัก','เบา')
        d['goals'][d['name']] = (d['minutes'],text)
        d['step']='subjects'
        return question(f"บันทึก {d['name']} {d['minutes']} นาที ({text})",'เพิ่มวิชา','เลือกวัน')
    if text == 'เลือกวัน' or (step=='range' and text=='บันทึกวันนี้'):
        d['step']='days'
        return question('เลือกวันที่ต้องการกรอก วันที่เว้นไว้ถือว่าไม่ว่าง',*DAYS,'ดูสรุป')
    if step=='days' and text in DAYS:
        d.update(day=text,step='range')
        return question(f'วัน{text} ว่างช่วงไหน? พิมพ์เวลา เช่น 09:00–11:00','วันนี้ไม่ว่าง')
    if step=='range':
        periods=d['times'].setdefault(d['day'],[])
        if text=='วันนี้ไม่ว่าง':
            periods.clear()
            d['step']='days'
            return question('บันทึกว่าวันนี้ไม่ว่าง เลือกวันต่อไป',*DAYS,'ดูสรุป')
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
        return question('\n'.join(lines),'สร้างตาราง','เพิ่มวิชา','เลือกวัน')
    if step=='review' and text=='สร้างตาราง':
        goals={s:m for s,(m,_) in d['goals'].items()}
        heavy={s for s,(_,level) in d['goals'].items() if level=='หนัก'}
        free={day:(True,periods) for day,periods in d['times'].items()}
        result=format_plan(goals,free,*plan(goals,heavy,free,{},10,20))
        del drafts[user]
        return [{'type':'text','text':s} for s in (result if isinstance(result,list) else [result])]
    return question('เลือกขั้นตอนถัดไป','เพิ่มวิชา','เลือกวัน','ดูสรุป')


def send_replies(events, token):
    for event in events:
        if not isinstance(event, dict):
            continue
        reply_token = event.get('replyToken')
        if not isinstance(reply_token, str) or not reply_token:
            continue
        if event.get('type') == 'follow':
            messages = [{'type': 'text', 'text': 'ยินดีต้อนรับครับ! ถ้าเข้ามาครั้งแรก ให้พิมพ์ “สร้างตาราง” แล้วเลือกวิชา ตั้งเป้าหมาย และระบุเวลาว่างของคุณ บอตจะจัดตารางอ่านหนังสือประจำสัปดาห์ให้ครับ'}]
        elif event.get('type') == 'message':
            message = event.get('message', {})
            if not isinstance(message, dict) or message.get('type') != 'text' or not isinstance(message.get('text'), str):
                continue
            source = event.get('source', {})
            user = source.get('userId') if source.get('type') == 'user' else None
            with form_lock:
                messages = form(user, message['text'])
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
                    workers.submit(send_replies, events, token)
                self.respond(200)

        with ThreadingHTTPServer(('0.0.0.0', port), Webhook) as server:
            server.serve_forever()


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
