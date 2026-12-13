import requests
import hashlib
import json
import os
import re
import shutil
import time
import freetype
import math
import qrcode
from html import unescape
from unicodedata import normalize
from PIL import Image, ImageDraw, ImageFont
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from tempfile import NamedTemporaryFile
from pytz import timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from draw import compose_from_strlist, IMG_TAG_RE, image_attrs

current_dir = os.path.dirname(os.path.abspath(__file__))
home_dir = os.environ.get("YUKETANG_HOME", current_dir)
data_dir = os.path.join(home_dir, "data")
os.makedirs(data_dir, exist_ok=True)
qr_dir = os.path.join(data_dir, "qr")
os.makedirs(qr_dir, exist_ok=True)
os.chdir(home_dir)

with open('config.json', 'r', encoding='utf-8') as f:
    config = json.load(f)

timeout = config['util']['timeout']
threads = config['util']['threads']
tz = timezone(config['util']['timezone'])

def freeze(o):
    if isinstance(o, dict):
        # 键值递归冻结，转为无序的 frozenset
        return frozenset((k, freeze(v)) for k, v in o.items())
    elif isinstance(o, list) or isinstance(o, tuple):
        c = Counter(freeze(x) for x in o)
        return frozenset(c.items())
    elif isinstance(o, set):
        return frozenset(freeze(x) for x in o)
    else:
        return o  # 假定类型可哈希

def equal_unordered(a, b):
    return freeze(a) == freeze(b)

def generate_qrcode(url, name):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("登录响应中的 qrcode 链接为空或格式错误")
    safe_name = sanitize_filename(name)
    qr_filename = os.path.join(qr_dir, f"qrcode_{safe_name}.jpg")

    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")

    title = str(name).replace("\n", "").strip("[] \t")[:20] or "QR"

    def _load_font(size):
        try:
            return ImageFont.truetype("msyh.ttc", size)
        except Exception:
            return ImageFont.load_default()

    size = max(12, qr_img.width // 12)
    font = _load_font(size)
    draw_tmp = ImageDraw.Draw(qr_img)
    bbox = draw_tmp.textbbox((0, 0), title, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    while tw > int(qr_img.width * 0.9) and size > 8:
        size -= 2
        font = _load_font(size)
        bbox = draw_tmp.textbbox((0, 0), title, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

    pad_top = max(8, qr_img.height // 20)
    pad_between = max(6, qr_img.height // 40)
    canvas_h = pad_top + th + pad_between + qr_img.height
    canvas = Image.new("RGB", (qr_img.width, canvas_h), "white")
    draw = ImageDraw.Draw(canvas)
    x_text = (canvas.width - tw) // 2
    y_text = pad_top
    draw.text((x_text, y_text), title, font=font, fill="black")
    canvas.paste(qr_img, (0, y_text + th + pad_between))
    tmp = NamedTemporaryFile(dir=qr_dir, suffix=".tmp", delete=False)
    try:
        with tmp:
            canvas.save(tmp, format="JPEG")
        os.replace(tmp.name, qr_filename)
    finally:
        if os.path.exists(tmp.name):
            os.remove(tmp.name)
    print(f"[{name}]\n登录二维码已保存为{qr_filename}")
    terminal_qr = qrcode.QRCode()
    terminal_qr.add_data(url)
    try:
        terminal_qr.print_ascii(invert=True)
    except UnicodeEncodeError:
        for row in terminal_qr.get_matrix():
            print("".join("##" if cell else "  " for cell in row))
    return qr_filename

def cookie_date(response):
    set_cookie_str = response.headers.get('Set-Cookie', '')
    expires_regex = re.compile(r'expires=([^;]+)')
    expires_matches = expires_regex.findall(set_cookie_str)
    expires_datetimes = [int(datetime.strptime(date_str, '%a, %d-%b-%Y %H:%M:%S GMT').replace(tzinfo=timezone('UTC')).timestamp() * 1000) for date_str in expires_matches]
    nearest_expires = min(expires_datetimes, default=None)
    return nearest_expires

def rfc1123_gmt_to_ts(date_str):
    dt = parsedate_to_datetime(date_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())

def clear_folder(folder_path):
    try:
        if os.path.isfile(folder_path) or os.path.islink(folder_path):
            os.unlink(folder_path)
        elif os.path.isdir(folder_path):
            shutil.rmtree(folder_path)
    except Exception as e:
        print(f"删除 {folder_path} 时发生错误。原因: {e}")
    os.makedirs(folder_path)

def download_image(item, folder, retry_delay=5, backoff=1.5, max_delay=60):
    if not item.get('cover'):
        return
    url = item['cover']
    file_path = os.path.join(folder, f"raw_{item['index']}.jpg")
    delay = max(1, int(retry_delay))

    while True:
        try:
            response = requests.get(url, timeout=timeout)
            if response.status_code == 200 and response.content:
                with open(file_path, 'wb') as f:
                    f.write(response.content)
                return
            else:
                print(f"下载图片 {item.get('index')} 失败: HTTP {response.status_code}, {len(response.content) if response.content else 0} bytes")
        except Exception as e:
            print(f"下载图片 {item.get('index')} 时发生错误: {e}")

        # 失败后等待再试
        time.sleep(delay)
        delay = min(int(delay * backoff), max_delay)

def download_images_to_folder(slides, folder):
    futures = []
    with ThreadPoolExecutor(max_workers=threads) as executor:
        for item in slides:
            futures.append(executor.submit(download_image, item, folder))
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as e:
                print(f"下载任务异常: {e}")

def sanitize_filename(name):
    name = re.sub(r'[\x00-\x1f]', '', str(name))
    return re.sub(r'[\\/:*?"<>|]', '_', name)

def images_to_pdf(folder, output_path):
    if not os.path.exists(folder):
        print(f"文件夹 {folder} 不存在")
        return

    image_files = [f for f in os.listdir(folder)
                   if f.lower().endswith('.jpg') and f.lower().startswith('raw_') and os.path.splitext(f)[0][4:].isdigit()]
    image_files.sort(key=lambda x: int(os.path.splitext(x)[0][4:]))
    image_files = [os.path.join(folder, f) for f in image_files]

    images = [Image.open(f).convert('RGB') for f in image_files]
    if images:
        images[0].save(output_path, save_all=True, append_images=images[1:])
        print(f"PDF文件已生成: {output_path}")
    else:
        print("没有找到任何图片文件")

def convert_date(timestamp_ms):
    timestamp_s = timestamp_ms / 1000
    dt = datetime.fromtimestamp(timestamp_s, tz=timezone('UTC')).astimezone(tz)
    formatted_date = dt.strftime('%Y年%m月%d日%H时%M分%S秒')
    return formatted_date

def check_time(target_time_str, minutes):
    target_time = tz.localize(datetime.strptime(target_time_str, "%Y年%m月%d日%H时%M分%S秒"))
    target_time_minus = target_time - timedelta(minutes=minutes)
    current_time = datetime.now(tz)
    return current_time < target_time_minus

def check_time2(time_dict):
    today = str(datetime.now(tz).weekday() + 1)
    if today not in time_dict:
        return True
    time = time_dict[today]
    given_time = datetime.strptime(time, "%H:%M").time()
    current_time = datetime.now(tz).time()
    return current_time >= given_time

def fmt_num(v):
    s = format(float(v)/100.0, f".15f")
    s = s.rstrip("0").rstrip(".")
    return s or "0"

def format_json_to_text(json_data, list_data):
    index_data = []
    if not json_data:
        return "问题列表: 无"
    text_result = "问题列表:\n"
    for index, problem_info in json_data.items():
        if index in list_data:
            index_data.append(problem_info['index'])
        text_result += "-"*20 + "\n"
        body = problem_info.get('body', '未知问题')
        problemType = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}.get(problem_info['problemType'], "其它题型")
        text_result += f"PPT: 第{problem_info['index']}页 {problemType} {fmt_num(problem_info.get('score', 0))}分\n问题: {body}\n"
        if 'options' in problem_info:
            for option in problem_info['options']:
                text_result += f"- {option['key']}: {option['value']}\n"
    text_result += "已解锁问题:"
    if not index_data:
        text_result += "\n无"
    else:
        for item in index_data:
            text_result += f"\n- PPT第{item}页"
    return text_result

def convert_body_to_text(body, img=False):
    def image(match):
        tag = match.group()
        attrs = image_attrs(tag)
        if "kfformula" in attrs.get("class", "").split() and attrs.get("data-latex"):
            return "$" + attrs["data-latex"] + "$"
        return re.sub(r"[\r\n]+", " ", tag) if img else ""

    text = re.sub(r'^<div class="custom_ueditor_cn_body">|</div>$', r'', body)
    text = re.sub(r'<audio.*?</audio>', r'\r', text)
    text = IMG_TAG_RE.sub(image, text)
    text = re.sub(r'</?pre\b[^>]*>', '', text)
    text = re.sub(r'<span[^>]*>|</span>|<strong>|</strong>|<em>|</em>|&#8203;', r'', text)
    text = re.sub(r'<p[^>]*>|</p>|<br/>', r'\r', text)
    text = re.sub(r'[\n\r]+', r'\r', text)
    text = text.strip()
    text = unescape(text).replace('\xa0', ' ')
    if img and text.startswith('<img'): text = '\r' + text
    return text

EXAM_TYPE_NAMES = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}

def exam_digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()

def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)

def paper_questions(data):
    """两种卷型统一展开。只提取题面，保留原始 HTML、选项顺序和编号。"""
    rows = data.get("problems") or []
    groups = rows if data.get("has_problem_dict") else [{"problems": rows}]
    for group in groups:
        title = group.get("title") or ""
        materials = [s for s in (title, group.get("description"), group.get("Body"))
                     if s and not re.fullmatch(r"第[一二三四五六七八九十百\d]+大题", s.strip())]
        for p in group.get("problems") or []:
            options = p.get("Options") or []
            q = {
                "GroupBody": "\n".join(dict.fromkeys(materials)),
                "Body": p.get("Body") or "",
                "Version": p.get("Version"), "TypeRenameText": p.get("TypeRenameText") or "",
                "Options": [{"key": o.get("key"), "value": str(o["value"]) if o.get("value") is not None else ""}
                            for o in options if isinstance(o, dict)],
            }
            try:
                q["ProblemType"] = int(p.get("ProblemType") or 0)
                if q["ProblemType"] == 3:
                    count = p.get("PollingCount")
                    q.update(PollingCount=int(count) if count is not None else 1, voteMode=p.get("voteMode"))
            except (ValueError, TypeError):
                q["ProblemType"] = 0
            if len(options) != len(q["Options"]):
                q["ProblemType"] = 0
            if q["ProblemType"] == 4:
                q["Blanks"] = [{k: b[k] for k in ("Num", "CaseSensitive", "FuzzyMatch") if k in b}
                               if isinstance(b, dict) else {} for b in p.get("Blanks") or []]
                q["OrderInsensitive"] = p.get("OrderInsensitive", False)
            if q["ProblemType"] == 5 and p.get("AllowResults"):
                q["AllowResults"] = p["AllowResults"]
            yield p, q, title

def blank_numbers(q):
    return [int(b["Num"]) if str(b.get("Num")).isdecimal() else i
            for i, b in enumerate(q.get("Blanks", []), 1)]

def question_key(q):
    # 只对用于比较的副本排序，绝不改写首次收到的题面。
    identity = q.copy()
    identity.pop("Version", None)  # 版本留作核对，指纹只取实际题面。
    if q["ProblemType"] not in EXAM_TYPE_NAMES:
        return None
    opts = q["Options"]
    keys = [o["key"] for o in opts]
    if q["ProblemType"] in (1, 2, 3, 6):
        if not keys or any(not isinstance(k, str) or not k.strip() for k in keys) or len(set(keys)) != len(keys):
            return None
    if q["ProblemType"] == 4 and not q["Blanks"]:
        return None
    if q["ProblemType"] == 5 and "text" not in identity.pop("AllowResults", ["text"]):
        return None
    if q["ProblemType"] == 6:
        identity["Options"] = sorted((o["key"], o["value"]) for o in opts)
    elif q["ProblemType"] in (1, 2, 3):
        values = [o["value"] for o in opts]
        def visible(html):
            return normalize("NFKC", unescape(re.sub(r"<[^>]+>", " ", html)))

        options = "\n".join(map(visible, values))
        stem = visible("\n".join([q["GroupBody"], q["TypeRenameText"], q["Body"]]))
        text = stem + "\n" + options
        # 数值范围和单位会出现在理工科题干中，例如“100℃以上”“2 A”。
        text = re.sub(r"(\d)\s*(?:°[CF]|[%度岁元]|[a-zA-Z]+)?\s*以[上下]", r"\1", text)
        reference = r"(?:[均皆都全]|所有|[各选]项|说法|答案|[一二两三四五六七八九十\d]+\s*[个项])"
        relative = (rf"(?:以上|上述)\s*{reference}"
                    r"|(?:最后|倒数第?|第|前|后)\s*[一二两三四五六七八九十\d]+\s*[个项条]"
                    r"|最后(?:的)?(?:选项|一项)|(?:all|none) of the above|\b(?:first|last|previous|next) (?:option|choice)\b")
        if not all(v.strip() for v in values) or len(set(values)) != len(values) or re.search(relative, text, re.I):
            return exam_digest(identity)
        if re.search(r"以下\s*" + reference, options):
            return exam_digest(identity)
        # 单个编号可独立出现。多个字母连写时，只在选项内容或明确引用中识别。
        text = re.sub(r"(?<=\d)[ \t]*A(?![a-zA-Z])|°[ \t]*[CF]", "", text)
        words = re.findall(r"(?<![a-zA-Z\d])[A-Z](?![a-zA-Z\d])", text)
        words += re.findall(r"(?:选项|[选取]|答案[为是]?|options?\b)\s*([A-Z]{2,})(?![a-zA-Z])", text, re.I)
        words += re.findall(r"(?<![a-zA-Z\d])([A-Z]{2,})\s*(?:选项|正确|错误|[两三四五\d]项|[项均都皆全对错和与])", text)
        words += [v.strip() for v in text.splitlines() if re.fullmatch(r"[A-Z]{2,}", v.strip())]
        refers = any(word in keys or (len(set(word)) == len(word) and set(word).issubset(keys)) for word in words)
        identity["Options"] = sorted(zip(keys, values)) if refers else sorted(values)
    return exam_digest(identity)

def option_map(source, target):
    """把同一道题的源选项编号映射到目标编号。"""
    if {o["key"]: o["value"] for o in source} == {o["key"]: o["value"] for o in target}:
        return {o["key"]: o["key"] for o in source}
    by_value = {o["value"]: o["key"] for o in target}
    if len(by_value) != len(source) or len(source) != len(target):
        raise ValueError("选项无法唯一对应")
    return {o["key"]: by_value[o["value"]] for o in source}

def exam_problem(q, images=False):
    def text(s):
        return convert_body_to_text(s, images)
    return {
        "problemType": q["ProblemType"],
        "body": "\r".join(filter(None, map(text, (q["GroupBody"], q["TypeRenameText"], q["Body"])))),
        "option_keys": [o["key"] for o in q["Options"]],
        "option_values": [text(o["value"]) for o in q["Options"]],
        "num_blanks": len(q.get("Blanks", [])),
        "blank_numbers": blank_numbers(q),
        "strict_options": True,
        "pollingCount": q.get("PollingCount", 1),
    }

def question_lines(page, q, images=False):
    p = exam_problem(q, images)
    title = f"第{page}题 {EXAM_TYPE_NAMES.get(q['ProblemType'], '其它题型')}"
    if p["problemType"] == 3:
        title += f" 最多投票{p['pollingCount']}项"
    lines = [title, *p["body"].split("\r")]
    for k, v in zip(p["option_keys"], p["option_values"]):
        lines.extend(f"- {k}: {v}".split("\r"))
    return lines

def render_questions(folder, questions, pdf, *, batch=False, notify=print):
    pages = {}
    for key, q in questions.items():
        page = len(pages) + 1
        image = folder / f"raw_{page}.jpg"
        lines = question_lines(page, q, True)
        complete = compose_from_strlist(lines, image)
        if not complete and batch:
            complete = compose_from_strlist(lines, image)
        if not complete:
            if batch:
                image.unlink(missing_ok=True)
                continue
            notify(f"试卷第 {page} 题图片不完整，已在个人 PDF 中标注")
        pages[page] = key
    if pages:
        images_to_pdf(folder, pdf)
    return pages

def has_answer(value):
    if isinstance(value, dict):
        return any(map(has_answer, value.values()))
    if isinstance(value, list):
        return any(map(has_answer, value))
    if type(value) in (int, float):
        return True
    return bool(value.strip()) if isinstance(value, str) else bool(value)

def map_answer(item, values, *, reverse=False):
    tp = item["problemType"]
    if tp in (1, 2, 3, 6):
        mapping = item["options"]
        if reverse:
            mapping = {v: k for k, v in mapping.items()}
        if not isinstance(values, list) or not values or not all(isinstance(k, str) and k in mapping for k in values):
            return None
        limit = {1: 1, 6: 1, 3: item.get("limit", 1)}.get(tp, len(mapping))
        if len(set(values)) != len(values) or len(values) > limit:
            return None
        return [mapping[k] for k in values]
    if tp == 4:
        numbers = item.get("blank_numbers") or range(1, item["blanks"] + 1)
        if isinstance(values, dict):
            values = [values.get(str(i), values.get(i)) for i in numbers]
        if isinstance(values, list):
            filled = {str(i): v for i, v in zip(numbers, values)
                      if (isinstance(v, str) and v.strip()) or type(v) in (int, float)}
            return filled or None
    if tp == 5:
        if isinstance(values, dict):
            values = values.get("content")
        if isinstance(values, list) and len(values) == 1:
            values = values[0]
        if isinstance(values, str) and values.strip():
            return {"content": values, "attachments": {"filelist": []}}

def synced_answer(item, masters, current):
    # 本人作答使用本卷编号，先还原到首次题面，再和其他主控一起按优先级取值。
    blanks = {}
    for master in masters:
        if master is None:
            answer = map_answer(item, current, reverse=True)
        else:
            answer = master.get(item["sync_key"])
        if not answer: continue
        if item["problemType"] != 4:
            return map_answer(item, answer)
        for number, text in answer.items():
            blanks.setdefault(number, text)
    return blanks or None

async def recv_json(websocket):
    server_response = await websocket.recv()
    # print(f"Received from server: {server_response}")
    info = json.loads(server_response)
    return info

def draw_cn_text_no_pillow(im, text, vpos, k):
    if not isinstance(im, Image.Image):
        raise TypeError("draw_cn_text_no_pillow 现在要求传入 PIL.Image 对象")

    face = freetype.Face("msyh.ttc")
    w = im.width
    scale_ref = max(0.6, w / 1200.0)
    font_size = int(64 * scale_ref / k)
    face.set_pixel_sizes(0, font_size)

    size = face.size
    ascender  = (size.ascender  >> 6) if hasattr(size, "ascender")  else font_size
    descender = (size.descender >> 6) if hasattr(size, "descender") else 0

    # 渲染每个字的灰度位图
    pen_x = 0
    glyphs = []
    for ch in text:
        face.load_char(ch, freetype.FT_LOAD_RENDER | freetype.FT_LOAD_TARGET_NORMAL)
        bmp = face.glyph.bitmap
        if bmp.width and bmp.rows:
            bm_img = Image.frombytes('L', (bmp.width, bmp.rows), bytes(bmp.buffer))
        else:
            bm_img = Image.new('L', (0, 0))
        glyphs.append({
            "image":   bm_img,
            "top":     face.glyph.bitmap_top,
            "left":    face.glyph.bitmap_left,
            "advance": face.glyph.advance.x >> 6
        })
        pen_x += glyphs[-1]["advance"]

    text_w = max(1, pen_x)
    text_h = ascender - descender
    if text_h <= 0:
        return im

    # 组装整行文字的遮罩
    mask = Image.new('L', (text_w, text_h), 0)
    pen_x = 0
    for g in glyphs:
        bm = g["image"]
        if bm.size == (0, 0):
            pen_x += g["advance"]
            continue
        x = pen_x + g["left"]
        y = ascender - g["top"]
        if x >= 0 and y >= 0:
            mask.paste(bm, (x, y))
        pen_x += g["advance"]

    # 计算放置位置
    pad   = int(8 * scale_ref)
    bgpad = int(6 * scale_ref)
    x1 = max(0, pad - bgpad)

    if vpos == 'top':
        cy = int(im.height * 0.25)
    elif vpos == 'middle':
        cy = im.height // 2
    else:
        cy = int(im.height * 0.75)
    y1 = max(0, cy - text_h // 2 - bgpad)

    # 叠加到原图
    box = (x1 + bgpad, y1 + bgpad, x1 + bgpad + text_w, y1 + bgpad + text_h)
    # 裁剪以防越界
    box = (min(box[0], im.width), min(box[1], im.height),
           min(box[2], im.width), min(box[3], im.height))
    if box[2] > box[0] and box[3] > box[1]:
        w_box, h_box = box[2] - box[0], box[3] - box[1]
        black = Image.new('RGB', (w_box, h_box), (0, 0, 0))
        mask_crop = mask.crop((0, 0, w_box, h_box))
        im.paste(black, box, mask_crop)
    return im

def concat_vertical_cv(folder, image_type, quality, questionList, mark):
    # 收集并排序文件(raw_数字.jpg)
    files = [f for f in os.listdir(folder)
             if f.lower().endswith('.jpg') and f.lower().startswith('raw_') and os.path.splitext(f)[0][4:].isdigit()]
    files.sort(key=lambda x: int(os.path.splitext(x)[0][4:]))
    files = [os.path.join(folder, f) for f in files]

    if not files:
        print(f"文件夹 {folder} 中没有任何图片文件")
        return

    if image_type == 3:
        if not questionList:
            return
        sel = []
        for p in files:
            stem = os.path.splitext(os.path.basename(p))[0][4:]
            if stem.isdigit() and int(stem) in questionList:
                sel.append(p)
        files = sel
        if not files:
            print("questionList 中的页码没有匹配到任何文件")
            return

    RESAMPLE = getattr(Image, "LANCZOS", getattr(Image, "BICUBIC", 3))

    if image_type in (0, 1):
        for p in files:
            stem = os.path.splitext(os.path.basename(p))[0][4:]
            try:
                with Image.open(p) as im_src:
                    im = im_src.convert("RGB")
                    # k 的策略与原逻辑一致
                    k = 2 if image_type in (0, 1, 2) else max(2, math.ceil(math.sqrt(len(questionList))))
                    new_w = max(1, int(im.width / k))
                    new_h = max(1, int(im.height / k))
                    im = im.resize((new_w, new_h), RESAMPLE)

                    if image_type == 1 and mark:
                        txt = f"第{stem}页"
                        im = draw_cn_text_no_pillow(im, txt, 'top', k)
                        im = draw_cn_text_no_pillow(im, txt, 'middle', k)
                        im = draw_cn_text_no_pillow(im, txt, 'bottom', k)

                    outname = f"resized_{stem}.jpg" if image_type == 0 else f"mark_{stem}.jpg"
                    im.save(os.path.join(folder, outname), "JPEG")
            except Exception as e:
                print(f"跳过无法处理: {p} ({e})")
        return

    if image_type == 2:
        MAX_JPEG_DIM = 65000  # 避免超过 JPEG 维度极限
        k = 2
        max_w = 0
        total_h = 0
        valid_files = []

        orig = []
        for p in files:
            try:
                with Image.open(p) as im_src:
                    w, h = im_src.size
                orig.append((p, w, h))
            except Exception as e:
                print(f"跳过无法读取: {p} ({e})")

        if not orig:
            return

        gap = 50
        n = len(orig)
        max_w_raw = max(w for _, w, _ in orig)
        sum_h_raw = sum(h for _, _, h in orig)
        need_k_h = math.ceil((sum_h_raw + gap * (n - 1)) / max(1, (MAX_JPEG_DIM - 1)))
        need_k_w = math.ceil(max_w_raw / max(1, (MAX_JPEG_DIM - 1)))
        k = max(2, need_k_h, need_k_w)

        for p, w, h in orig:
            new_w = max(1, int(w / k))
            new_h = max(1, int(h / k))
            max_w = max(max_w, new_w)
            total_h += new_h
            valid_files.append((p, new_w, new_h))

        if not valid_files:
            return

        canvas_w = max_w
        canvas_h = total_h + gap * (len(valid_files) - 1)
        if canvas_w > MAX_JPEG_DIM or canvas_h > MAX_JPEG_DIM:
            scale = max(
                math.ceil(canvas_w / (MAX_JPEG_DIM - 1)),
                math.ceil(canvas_h / (MAX_JPEG_DIM - 1))
            )
            k *= scale
            max_w = 0
            total_h = 0
            valid2 = []
            for p, w, h in orig:
                nw = max(1, int(w / k))
                nh = max(1, int(h / k))
                max_w = max(max_w, nw)
                total_h += nh
                valid2.append((p, nw, nh))
            valid_files = valid2
            canvas_w = max_w
            canvas_h = total_h + gap * (len(valid_files) - 1)

        out = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        y = 0
        for idx, (p, new_w, new_h) in enumerate(valid_files):
            stem = os.path.splitext(os.path.basename(p))[0][4:]
            try:
                with Image.open(p) as im_src:
                    im = im_src.convert("RGB").resize((new_w, new_h), RESAMPLE)
                if mark:
                    txt = f"第{stem}页"
                    im = draw_cn_text_no_pillow(im, txt, 'top', k)
                    im = draw_cn_text_no_pillow(im, txt, 'middle', k)
                    im = draw_cn_text_no_pillow(im, txt, 'bottom', k)

                row_canvas = Image.new("RGB", (canvas_w, im.height), (255, 255, 255))
                row_canvas.paste(im, ((canvas_w - im.width) // 2, 0))
                out.paste(row_canvas, (0, y))
                y += im.height
                if idx < len(valid_files) - 1:
                    y += gap
            except Exception as e:
                print(f"拼接失败, 跳过: {p} ({e})")

        out_path = os.path.join(folder, "long.jpg")
        q = int(quality)

        try:
            out.save(out_path, "JPEG", quality=q, optimize=True)
        except Exception as e:
            print(f"保存长图失败(optimize=True), 重试无优化: {e}")
            try:
                out.copy().save(out_path, "JPEG", quality=q)
            except Exception as e2:
                print(f"保存长图再次失败: {e2}")
                return

        size_mb = os.path.getsize(out_path) / (1024 * 1024)
        while size_mb > 2 and q >= 5:
            q -= 4
            try:
                out.save(out_path, "JPEG", quality=q)
                size_mb = os.path.getsize(out_path) / (1024 * 1024)
            except Exception as e:
                print(f"降质重存失败: {e}")
                break
        if size_mb > 2 and q < 5:
            print("质量已降至最低, 仍无法满足文件大小要求")
        return

    if image_type == 3:
        n = len(files)
        if n == 0:
            return

        k = max(2, math.ceil(math.sqrt(len(questionList))))
        cell_w, cell_h = 0, 0
        valid_files = []
        for p in files:
            try:
                with Image.open(p) as im_src:
                    w, h = im_src.size
                new_w = max(1, int(w / k))
                new_h = max(1, int(h / k))
                cell_w = max(cell_w, new_w)
                cell_h = max(cell_h, new_h)
                valid_files.append((p, new_w, new_h))
            except Exception as e:
                print(f"跳过无法读取: {p} ({e})")

        if not valid_files:
            return

        rows = math.ceil(math.sqrt(n) * 1.2)
        cols = math.ceil(n / rows)
        gap = 40
        canvas_w = cols * cell_w + (cols - 1) * gap

        full_rows = n // cols
        last_row_count = n % cols
        used_rows = full_rows + (1 if last_row_count else 0)
        if used_rows == 0:
            used_rows = 1
        canvas_h = used_rows * cell_h + (used_rows - 1) * gap

        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))

        for i, (p, new_w, new_h) in enumerate(valid_files):
            stem = os.path.splitext(os.path.basename(p))[0][4:]
            try:
                with Image.open(p) as im_src:
                    im = im_src.convert("RGB").resize((new_w, new_h), RESAMPLE)
                if mark:
                    txt = f"第{stem}页"
                    im = draw_cn_text_no_pillow(im, txt, 'top', k)
                    im = draw_cn_text_no_pillow(im, txt, 'middle', k)
                    im = draw_cn_text_no_pillow(im, txt, 'bottom', k)

                row = i // cols
                row_count = last_row_count if (row == full_rows and last_row_count) else cols
                y = row * (cell_h + gap)
                row_width = row_count * cell_w + (row_count - 1) * gap
                start_x = 0 if row_count == cols else (canvas_w - row_width) // 2

                col_in_row = i % cols if row_count == cols else i - full_rows * cols
                x = start_x + col_in_row * (cell_w + gap)

                x_im = x + (cell_w - im.width) // 2
                y_im = y + (cell_h - im.height) // 2
                canvas.paste(im, (x_im, y_im))
            except Exception as e:
                print(f"网格粘贴失败, 跳过: {p} ({e})")

        canvas.save(os.path.join(folder, "grid.jpg"), "JPEG", quality=int(quality), optimize=True)
        return

    if image_type == 4:
        n = len(files)
        if n == 0:
            return

        k = 2
        cell_w, cell_h = 0, 0
        valid_files = []
        for p in files:
            try:
                with Image.open(p) as im_src:
                    w, h = im_src.size
                new_w = max(1, int(w / k))
                new_h = max(1, int(h / k))
                cell_w = max(cell_w, new_w)
                cell_h = max(cell_h, new_h)
                valid_files.append((p, new_w, new_h))
            except Exception as e:
                print(f"跳过无法读取: {p} ({e})")

        if not valid_files:
            return

        cols = math.ceil(math.sqrt(n) * 0.8)
        gap = 30
        rows = math.ceil(n / cols)
        canvas_w = cols * cell_w + (cols - 1) * gap

        full_rows = n // cols
        last_row_count = n % cols
        used_rows = full_rows + (1 if last_row_count else 0)
        if used_rows == 0:
            used_rows = 1
        canvas_h = used_rows * cell_h + (used_rows - 1) * gap

        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))

        for i, (p, new_w, new_h) in enumerate(valid_files):
            stem = os.path.splitext(os.path.basename(p))[0][4:]
            try:
                with Image.open(p) as im_src:
                    im = im_src.convert("RGB").resize((new_w, new_h), RESAMPLE)
                if mark:
                    txt = f"第{stem}页"
                    im = draw_cn_text_no_pillow(im, txt, 'top', k)
                    im = draw_cn_text_no_pillow(im, txt, 'middle', k)
                    im = draw_cn_text_no_pillow(im, txt, 'bottom', k)

                row = i // cols
                row_count = last_row_count if (row == full_rows and last_row_count) else cols
                y = row * (cell_h + gap)
                row_width = row_count * cell_w + (row_count - 1) * gap
                start_x = 0 if row_count == cols else (canvas_w - row_width) // 2

                col_in_row = i % cols if row_count == cols else i - full_rows * cols
                x = start_x + col_in_row * (cell_w + gap)

                x_im = x + (cell_w - im.width) // 2
                y_im = y + (cell_h - im.height) // 2
                canvas.paste(im, (x_im, y_im))
            except Exception as e:
                print(f"网格粘贴失败, 跳过: {p} ({e})")

        out_path = os.path.join(folder, "rect.jpg")
        q = int(quality)
        try:
            canvas.save(out_path, "JPEG", quality=q, optimize=True)
        except Exception as e:
            print(f"保存rect失败(optimize=True), 重试无优化: {e}")
            try:
                canvas.copy().save(out_path, "JPEG", quality=q)
            except Exception as e2:
                print(f"保存rect再次失败: {e2}")
                return

        max_bytes = 10 * 1024 * 1024
        size_b = os.path.getsize(out_path)
        while size_b > max_bytes and q >= 5:
            q -= 4
            try:
                canvas.save(out_path, "JPEG", quality=q)
                size_b = os.path.getsize(out_path)
            except Exception as e:
                print(f"降质重存失败: {e}")
                break
        if size_b > max_bytes and q < 5:
            print("质量已降至最低, 仍无法满足10MB大小限制")
        return
