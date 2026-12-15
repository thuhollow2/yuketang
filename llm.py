import json
import os
import requests
import base64
import time
import re
import ast
import hmac
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed

current_dir = os.path.dirname(os.path.abspath(__file__))
home_dir = os.environ.get("YUKETANG_HOME", current_dir)
data_dir = os.path.join(home_dir, "data")
os.makedirs(data_dir, exist_ok=True)
file_dir = os.path.join(data_dir, "file")
os.makedirs(file_dir, exist_ok=True)
os.chdir(home_dir)

with open('config.json', 'r', encoding='utf-8') as f:
    config = json.load(f)

timeout = config['llm']['timeout']
threads = config['llm']['threads']
models = config['llm']['models']

class ModelConfigError(ValueError):
    pass

def model_error(exc, config):
    if isinstance(exc, ModelConfigError):
        return "config", str(exc)
    if isinstance(exc, FileNotFoundError):
        return "input", str(exc)
    if isinstance(exc, requests.Timeout):
        return "request", f"模型请求超时（{timeout} 秒）"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        response = exc.response
        detail = f"HTTP {response.status_code} {response.reason or ''}".strip()
        try:
            body = response.json()
        except ValueError:
            return "request", detail
        error = body.get("error", body) if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(message, str) and message.strip():
            for key in ("apiKey", "apiToken", "accessToken", "accessKeyId", "accessKeySecret"):
                if config.get(key):
                    message = message.replace(config[key], "***")
            detail += "：" + " ".join(message.split())[:240]
        return "request", detail
    if isinstance(exc, requests.RequestException):
        return "request", type(exc).__name__
    return "model", f"{type(exc).__name__}: {exc}"

class LLMManager:
    def _generate_answer(self, folder, query, config):
        tp = config["type"]
        func = globals().get(f"generate_{tp}_answer")
        if func is None:
            raise ModelConfigError(f"不支持的模型类型 {tp}")
        start = time.monotonic()
        answer = func(query, folder, config)
        return {
            "name": config["name"], "type": tp, "model": config["model"],
            "score": config["score"], "usedTime": f"{time.monotonic() - start:.2f}s",
            "answer": answer,
        }

    def generateAnswer(self, folder, problems=None):
        reply = {"result": [], "best_answer": {}, "errors": [], "missing": []}

        def report(model, stage, detail):
            reply["errors"].append({"model": model, "stage": stage, "detail": detail})
            print(f"[{model}] {stage}: {detail}")

        if problems is None:
            try:
                with open(os.path.join(folder, "problems.txt"), "r", encoding="utf-8") as f:
                    problems = ast.literal_eval(f.read().strip())
            except (OSError, SyntaxError, ValueError) as exc:
                report("-", "problem", f"无法读取 problems.txt：{exc}")
                return reply
        reply["missing"] = list(problems)
        if not problems:
            report("-", "problem", "没有题目")
            return reply
        enabled = [m for m in models if m.get("enabled")]
        if not enabled:
            report("-", "config", "没有启用任何模型")
            return reply
        query = convert_problems_to_query(problems)
        with ThreadPoolExecutor(max_workers=threads) as pool:
            tasks = {pool.submit(self._generate_answer, folder, query, m): m for m in enabled}
            for future in as_completed(tasks):
                config = tasks[future]
                label = config.get("name") or config.get("model") or "-"
                try:
                    result = future.result()
                except Exception as exc:
                    report(label, *model_error(exc, config))
                    continue
                answer = result["answer"]
                if answer is None or (isinstance(answer, str) and not answer.strip()):
                    report(label, "empty", "接口返回了空内容")
                    continue
                parsed = convert_answer_to_dict(answer, problems)
                if parsed:
                    result["answer_dict"] = parsed
                    reply["result"].append(result)
                skipped = [str(page) for page in problems if page not in parsed]
                if skipped:
                    report(label, "parse", "未解析到有效答案的页码：" + ", ".join(skipped))

        # 得分和票数相同的候选答案沿用原有的投票顺序。
        reply["result"].sort(key=lambda r: -float(r["usedTime"][:-1]))
        for page, problem in problems.items():
            votes = [r for r in reply["result"] if page in r["answer_dict"]]
            if votes:
                reply["best_answer"][page] = vote_answers(
                    [r["answer_dict"][page] for r in votes],
                    problem["problemType"], [r["score"] for r in votes],
                )
        reply["result"].sort(key=lambda r: float(r["usedTime"][:-1]))
        reply["missing"] = [page for page in problems if page not in reply["best_answer"]]
        return reply

def vote_answers(answers, problem_type, scores=None):
    if problem_type in (1, 2, 3, 6):
        return best_item(answers, scores)
    result = []
    for column in zip(*answers):
        # 每空独立投票，缺答时同时去掉对应模型的权重。
        indices = [i for i, text in enumerate(column) if text]
        votes = [[column[i]] for i in indices]
        weights = [scores[i] for i in indices] if scores else None
        result.append(best_item(votes, weights)[0] if votes else "")
    return result

def best_item(lst, scoreList=None):
    freq = {}
    score = {}
    seen = set()
    unique = []
    for idx, it in enumerate(lst):
        k = tuple(it)
        if k not in seen:
            seen.add(k)
            unique.append(it)
        freq[k] = freq.get(k, 0) + 1
        if scoreList:
            s = score.get(k, 0) + scoreList[idx]
        else:
            s = score.get(k, 0) + 1
        score[k] = s
    unique.sort(key=lambda x: (-score[tuple(x)], -freq[tuple(x)], len(x)))
    return unique[0]

def convert_problems_to_query(problems):
    if not problems:
        return ""
    query_parts = []
    format_parts = []
    pages = list(problems.keys())
    for page, details in problems.items():
        query_part = f"第{page}页是"
        format_part = f"\"{page}\": "
        tp = details['problemType']
        if tp == 1:
            query_part += "单选题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            for index, val in enumerate(details['option_values']):
                if val.strip():
                    query_part += f"选项{details['option_keys'][index]}是\"{val.strip()}\","
                else:
                    query_part += f"选项{details['option_keys'][index]}参考该页内容,"
            query_part += "你应该从\"" + ",".join(details['option_keys']) + "\"中选出最符合的一个选项"
            format_part += f"[\"{details['option_keys'][0]}\"]"
        elif tp == 2:
            query_part += "多选题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            for index, val in enumerate(details['option_values']):
                if val.strip():
                    query_part += f"选项{details['option_keys'][index]}是\"{val.strip()}\","
                else:
                    query_part += f"选项{details['option_keys'][index]}参考该页内容,"
            query_part += "你应该从\"" + ",".join(details['option_keys']) + "\"中选出最符合的一个或多个选项"
            format_part += json.dumps(details["option_keys"][:2], ensure_ascii=False)
        elif tp == 3:
            query_part += "投票题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            for index, val in enumerate(details['option_values']):
                if val.strip():
                    query_part += f"选项{details['option_keys'][index]}是\"{val.strip()}\","
                else:
                    query_part += f"选项{details['option_keys'][index]}参考该页内容,"
            if details['pollingCount'] > 1:
                query_part += "你应该从\"" + ",".join(details['option_keys']) + "\"中选出最符合的一个或多个选项，最多" + str(details['pollingCount']) + "个选项"
            else:
                query_part += "你应该从\"" + ",".join(details['option_keys']) + "\"中选出最符合的一个选项"
            format_part += f"[\"{details['option_keys'][0]}\"]"
        elif tp == 4:
            query_part += "填空题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            numbers = details.get("blank_numbers") or range(1, details["num_blanks"] + 1)
            if details.get("missing_blanks"):
                labels = "、".join(f"[填空{i}]" for i in details["missing_blanks"])
                query_part += f'本轮只回答{labels}，按原题顺序返回，其他位置保留空字符串 ""'
            elif details.get("strict_options"):
                labels = "、".join(f"[填空{i}]" for i in numbers)
                query_part += f'请按{labels}的顺序逐空回答，无法确定的空请在原位置保留空字符串 ""'
            elif details['num_blanks'] > 1:
                query_part += f"你应该在\"[填空1]\"至\"[填空{details['num_blanks']}]\"处填上共{details['num_blanks']}个答案"
            else:
                query_part += f"你应该在\"[填空1]\"处填上1个答案"
            missing = details.get("missing_blanks") or numbers
            format_part += json.dumps([f"[填空{i}]答案" if i in missing else "" for i in numbers], ensure_ascii=False)
        elif tp == 5:
            query_part += "主观题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            query_part += "你应该结合题目给出一个答案,尽量简明扼要"
            format_part += "[\"主观题答案\"]"
        elif tp == 6:
            query_part += "判断题,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            for index, val in enumerate(details['option_values']):
                if val.strip():
                    query_part += f"选项{details['option_keys'][index]}是\"{val.strip()}\","
                else:
                    query_part += f"选项{details['option_keys'][index]}参考该页内容,"
            query_part += "你应该从\"" + ",".join(details['option_keys']) + "\"中选出最符合的一个选项"
            format_part += f"[\"{details['option_keys'][0]}\"]"
        else:
            query_part += "其它题型,"
            if details.get('body').strip():
                query_part += f"题目是\"{details['body'].strip()}\","
            else:
                query_part += "题目参考该页内容,"
            query_part += "请根据题目内容进行回答"
            format_part += "[\"合适答案\"]"
        query_parts.append(query_part)
        format_parts.append(format_part)
    if not query_parts or not format_parts:
        return ""
    query = "这些是课程文件,请你先仔细阅读完所有内容,理解所有知识后,再严谨准确地解答并只解答以下页码的题目:" + ",".join([str(p) for p in pages]) + "." + ";".join(query_parts) + "."
    query += "解答完毕后可以得到一个字典,键是页码,值是选项列表(适用于单选题,判断题,多选题和投票题,单选题应给出只含一个选项的列表,如[\"A\"];判断题应给出只含一个选项的列表,如[\"true\"];多选题应给出含一个或多个选项的列表,如[\"A\", \"B\"];投票题应给出含合适个选项的列表,如[\"A\"])或答案列表(适用于填空题,主观题和其它题型,填空题应给出数量与填空处相等的答案的列表,主观题应给出只含一个答案的列表,其他题型给出含合适答案的列表),字典必须写成一行字符串.最终答案必须在该字符串前面和后面都加上5个\"~\"."
    query += "最终答案格式可参照如下: ~~~~~{" + ", ".join(format_parts) + "}~~~~~ .按上述要求,请你给出并只给出最终答案."
    return query

def normalize_page_answer(values, problem):
    if not isinstance(values, list) or not values:
        return []
    tp = problem["problemType"]
    if tp in (1, 2, 3, 6):
        options = [key for key in problem["option_keys"] if key in values]
        # 按题缓存时，不能把含无效选项的结果截断后当成有效答案。
        if problem.get("strict_options") and (len(options) != len(values) or (tp in (1, 6) and len(values) != 1)):
            return []
        if tp in (1, 6):
            return options[:1]
        if tp == 3 and len(options) > problem["pollingCount"]:
            return []
        return options
    if tp == 4:
        missing = problem.get("missing_blanks")
        if missing and len(values) == len(missing):
            filled = [""] * problem["num_blanks"]
            for i, value in zip(missing, values):
                filled[i - 1] = value
            values = filled
        if len(values) != problem["num_blanks"]:
            return []
        if problem.get("strict_options"):
            if any(v is not None and type(v) not in (str, int, float) for v in values):
                return []
            blanks = ["" if v is None else str(v).strip() for v in values]
            return blanks if any(blanks) else []
    if tp == 5 and len(values) != 1:
        return []
    if not all(isinstance(value, str) and value.strip() for value in values):
        return []
    return [value.strip() for value in values]

def parse_answer_candidates(text):
    decoder = json.JSONDecoder()
    escapes = re.compile(r'\\["\\nrt]')
    marked, plain = [], []
    end = 0
    for match in re.finditer(r'(~\s*)?\{(?=\s*["\\])', text):
        if match.start() < end:
            continue
        start = match.end() - 1
        candidate = text[start:]
        # 部分服务将整段答案又转义了一次。普通 JSON 保留原始转义符。
        escaped = candidate[1:].lstrip().startswith("\\")
        if escaped:
            candidate = escapes.sub(lambda m: json.loads(f'"{m[0]}"'), candidate)
        try:
            parsed, length = decoder.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        end = start + length
        if escaped:
            for escape in escapes.finditer(text, start):
                if escape.start() >= end:
                    break
                end += 1
        if match[1] and candidate[length:].lstrip().startswith("~"):
            marked.append(parsed)
        else:
            plain.append(parsed)
    return marked or plain

def convert_answer_to_dict(answer, problems):
    if not isinstance(answer, str):
        return {}
    answers = {page: [] for page in problems}
    for parsed in parse_answer_candidates(answer):
        for page, problem in problems.items():
            values = normalize_page_answer(parsed.get(str(page)), problem)
            if values:
                answers[page].append(values)
    return {
        page: vote_answers(values, problems[page]["problemType"])
        for page, values in answers.items() if values
    }

def model_pdf_path(folder):
    for name in ("presentation.pdf", "questions.pdf"):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    # 兼容旧课件目录，排除推送时生成的单页和多页分卷。
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if name.lower().endswith(".pdf") and not re.search(r"_\d+(?:-\d+)?$", name[:-4]) and os.path.isfile(path):
            return path
    raise FileNotFoundError(f"目录 {folder} 中没有完整的 PDF 文件")

def upload_openai_file(folder, config):
    filepath = model_pdf_path(folder)
    with open(filepath, "rb") as f:
        files ={
            "file": (os.path.basename(filepath), f.read(), "application/pdf")
        }
    data = {
        "purpose": "user_data"
    }
    headers = {
        "Authorization": f"Bearer {config['apiKey']}"
    }
    r = requests.post("https://api.openai.com/v1/files", headers=headers, files=files, data=data, timeout=timeout)
    r.raise_for_status()
    return r.json()["id"]

def generate_openai_answer(query, folder, config):
    file_id = upload_openai_file(folder, config)
    if not file_id:
        return None
    content = [
        {"type": "input_text", "text": query},
        {"type": "input_file", "file_id": file_id}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_output_tokens": 10000,
        "input": []
    }
    if config['prompt']:
        payload["input"].append({"role": "system", "content": config['prompt']})
    payload["input"].append({"role": "user", "content": content})
    r = requests.post("https://api.openai.com/v1/responses", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = "\n".join([c.get("content", [])[0].get("text", "") for c in r.json().get("output", [{}]) if c.get("type", "") == "message"]).strip()
    return text

def upload_claude_file(folder, config):
    filepath = model_pdf_path(folder)
    headers = {
        "x-api-key": config['apiKey'],
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "files-api-2025-04-14"
    }
    with open(filepath, "rb") as f:
        files ={
            "file": (os.path.basename(filepath), f.read(), "application/pdf")
        }
    r = requests.post("https://api.anthropic.com/v1/files", headers=headers, files=files, timeout=timeout)
    r.raise_for_status()
    return r.json()["id"]

def generate_claude_answer(query, folder, config):
    file_id = upload_claude_file(folder, config)
    if not file_id:
        return None
    content = [
        {"type": "text", "text": query},
        {"type": "document", "source": {"type": "file", "file_id": file_id}, "citations": {"enabled": True}}
    ]
    headers = {
        "x-api-key": config['apiKey'],
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "files-api-2025-04-14",
        "content-type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": [
            {"role": "user", "content": content}
        ]
    }
    if config['prompt']:
        payload["system"] = [
            {"type": "text", "text": config['prompt']}
        ]
    r = requests.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload, timeout=timeout)
    r.raise_for_status()
    text = "\n".join([c.get("text", "") for c in r.json().get("content", [{}]) if c.get("type", "") == "text"]).strip()
    return text

def upload_grok_file(folder, config):
    filepath = model_pdf_path(folder)
    headers = {
        "Authorization": f"Bearer {config['apiKey']}"
    }
    data = {
        "purpose": "assistants"
    }

    with open(filepath, "rb") as f:
        files ={
            "file": (os.path.basename(filepath), f.read(), "application/pdf")
        }
    r = requests.post("https://api.x.ai/v1/files", headers=headers, files=files, data=data, timeout=timeout)
    r.raise_for_status()
    return r.json()["id"]

def generate_grok_answer(query, folder, config):
    file_id = upload_grok_file(folder, config)
    if not file_id:
        return None

    content = [
        {"type": "input_text", "text": query},
        {"type": "input_file", "file_id": file_id}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_output_tokens": 10000,
        "input": []
    }
    if config['prompt']:
        payload["input"].append({"role": "system", "content": config['prompt']})
    payload["input"].append({"role": "user", "content": content})
    r = requests.post("https://api.x.ai/v1/responses", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = "\n".join([c.get("content", [])[0].get("text", "") for c in r.json().get("output", [{}]) if c.get("type", "") == "message"]).strip()
    return text

def upload_gemini_file(folder, config):
    filepath = model_pdf_path(folder)
    with open(filepath, "rb") as f:
        data = f.read()
    display_name = os.path.basename(filepath)
    headers1 = {
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(len(data)),
        "X-Goog-Upload-Header-Content-Type": "application/pdf",
        "Content-Type": "application/json",
    }
    headers2 = {
        "Content-Length": str(len(data)),
        "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize",
    }
    body = {"file": {"display_name": display_name}}
    r1 = requests.post(f"https://generativelanguage.googleapis.com/upload/v1beta/files?key={config['apiKey']}", headers=headers1, data=json.dumps(body), timeout=timeout)
    r1.raise_for_status()
    upload_url = r1.headers["X-Goog-Upload-Url"]
    r2 = requests.post(upload_url, headers=headers2, data=data, timeout=timeout)
    r2.raise_for_status()
    return r2.json()['file']['uri']

def generate_gemini_answer(query, folder, config):
    file_uri = upload_gemini_file(folder, config)
    if not file_uri:
        return None
    parts = [
        {"file_data": {"file_uri": file_uri, "mime_type": "application/pdf"}}
    ]
    if config['prompt']:
        parts.append({"text": config['prompt']})
    parts.append({"text": query})
    payload = {
        "generationConfig": {
            "temperature": config["temperature"],
            "maxOutputTokens": 10000
        },
        "contents": [{"role": "user", "parts": parts}]
    }
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{config['model']}:generateContent?key={config['apiKey']}", headers={"Content-Type": "application/json"}, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = "".join(p.get("text", "") for p in r.json().get("candidates", [{}])[0].get("content", {}).get("parts", []) if p.get("text"))
    return text

def generate_cloudflare_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiToken']}",
        "Content-Type": "application/json"
    }
    payload = {
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post(f"https://api.cloudflare.com/client/v4/accounts/{config['accountId']}/ai/run/{config['model']}", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("result", {}).get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_openrouter_answer(query, folder, config):
    filepath = model_pdf_path(folder)
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:application/pdf;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "file", "file": {"filename": os.path.basename(filepath), "file_data": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "transforms": ["middle-out"],
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_poixe_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.poixe.com/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_siliconflow_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.siliconflow.cn/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def upload_deepseek_file(folder, config):
    filepath = os.path.join(folder, "grid.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    headers = {
        "Authorization": f"Bearer {config['apiKey']}"
    }
    data = {
        "purpose": "user_data",
        "expires_after[anchor]": "created_at",
        "expires_after[seconds]": "86400"
    }
    with open(filepath, "rb") as f:
        files = {
            "file": (os.path.basename(filepath), f.read(), "image/jpeg")
        }
    r = requests.post("https://api.deepseek.com/files", headers=headers, files=files, data=data, timeout=timeout)
    r.raise_for_status()
    file_id = r.json()["id"]
    return file_id

def generate_deepseek_answer(query, folder, config):
    file_id = upload_deepseek_file(folder, config)
    if not file_id:
        return None
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    content = [
        {"type": "text", "text": query},
        {"type": "file", "file_id": file_id}
    ]
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "thinking": {"type": "disabled"},
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.deepseek.com/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_zhipu_answer(query, folder, config):
    filepath = os.path.join(folder, "rect.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://open.bigmodel.cn/api/paas/v4/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_dmxapi_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Accept": "application/json",
        "Authorization": config['apiKey'],
        "User-Agent": "DMXAPI/1.0.0",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://www.dmxapi.cn/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_modelscope_answer(query, folder, config):
    filepath = os.path.join(folder, "rect.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['accessToken']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api-inference.modelscope.cn/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_moonshot_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.moonshot.cn/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_volcengine_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "thinking": {
            "type": "enabled"
        },
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://ark.cn-beijing.volces.com/api/v3/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_poloapi_answer(query, folder, config):
    filepath = model_pdf_path(folder)
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:application/pdf;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "file", "file": {"filename": os.path.basename(filepath), "file_data": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://poloai.top/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_bailian_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "enable_thinking": True,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_qianfan_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "enable_thinking": True,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://qianfan.baidubce.com/v2/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_xunfei_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 8192,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://maas-api.cn-huabei-1.xf-yun.com/v2/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_minimax_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.minimaxi.com/v1/text/chatcompletion_v2", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def get_sensecore_access_token(config):
    now = int(time.time())
    header_json = json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(',', ':'), ensure_ascii=False).encode()
    payload_json = json.dumps(
        {"iss": config['accessKeyId'], "exp": now + 1800, "nbf": now - 5},
        separators=(',', ':'), ensure_ascii=False
    ).encode()
    header_b64 = base64.urlsafe_b64encode(header_json).rstrip(b'=').decode()
    payload_b64 = base64.urlsafe_b64encode(payload_json).rstrip(b'=').decode()
    signing_input = (header_b64 + "." + payload_b64).encode()
    sig = hmac.new(config['accessKeySecret'].encode(), signing_input, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b'=').decode()
    return header_b64 + "." + payload_b64 + "." + sig_b64

def generate_sensecore_answer(query, folder, config):
    access_token = get_sensecore_access_token(config)
    filepath = os.path.join(folder, "rect.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode('ascii')
    content = [
        {"type": "text", "text": query},
        {"type": "image_base64", "image_base64": b64}
    ]
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_new_tokens": 10000,
        "thinking": {
            "enabled": True
        },
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": [{"type": "text", "text": config['prompt']}]})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.sensenova.cn/v1/llm/chat-completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    message = r.json().get("data", {}).get("choices", [{}])[0].get("message", '')
    text = message.get("content", '') if isinstance(message, dict) else message
    return text

def upload_mistral_file(folder, config):
    filepath = model_pdf_path(folder)
    with open(filepath, "rb") as f:
        files ={
            "file": (os.path.basename(filepath), f.read(), "application/pdf")
        }
    data = {
        "purpose": "ocr"
    }
    headers = {
        "Authorization": f"Bearer {config['apiKey']}"
    }
    r = requests.post(f"https://api.mistral.ai/v1/files", headers=headers, files=files, data=data, timeout=timeout)
    r.raise_for_status()
    return r.json()["id"]

def generate_mistral_answer(query, folder, config):
    file_id = upload_mistral_file(folder, config)
    if not file_id:
        return None
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    r = requests.get(f"https://api.mistral.ai/v1/files/{file_id}/url?expiry=24", headers=headers, timeout=timeout)
    r.raise_for_status()
    file_url = r.json().get("url", '')

    content = [
        {"type": "text", "text": query},
        {"type": "document_url", "document_url": file_url}
    ]
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://api.mistral.ai/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_tencent_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    with open(filepath, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    data_uri = f"data:image/jpeg;base64,{b64}"
    content = [
        {"type": "text", "text": query},
        {"type": "image_url", "image_url": {"url": data_uri}}
    ]
    headers = {
        "Authorization": f"Bearer {config['apiKey']}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": config['model'],
        "temperature": config['temperature'],
        "max_tokens": 10000,
        "enable_enhancement": True,
        "messages": []
    }
    if config['prompt']:
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post("https://tokenhub.tencentmaas.com/v1/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

def generate_cohere_answer(query, folder, config):
    filepath = os.path.join(folder, "long.jpg")
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"文件 {filepath} 不存在")
    return generate_compatible_answer(query, folder, {**config, "baseURL": "https://api.cohere.ai/compatibility/v1"})

def generate_compatible_answer(query, folder, config):
    base_url = config.get('baseURL')
    if not isinstance(base_url, str) or not base_url.strip():
        raise ModelConfigError("compatible 类型需要填写 baseURL")
    base_url = base_url.strip().rstrip('/')
    if not base_url.lower().startswith(('http://', 'https://')):
        raise ModelConfigError("compatible 的 baseURL 必须以 http:// 或 https:// 开头")
    model = config.get('model')
    if not isinstance(model, str) or not model.strip():
        raise ModelConfigError("compatible 类型需要填写 model")
    api_key = config.get('apiKey') or ''
    if not isinstance(api_key, str):
        raise ModelConfigError("compatible 的 apiKey 必须为文本或留空")
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    content = query
    filepath = os.path.join(folder, "long.jpg")
    if os.path.exists(filepath):
        with open(filepath, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        content = [
            {"type": "text", "text": query},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        ]
    payload = {
        "model": model.strip(),
        "temperature": config.get('temperature', 0.2),
        "max_tokens": 8000,
        "messages": []
    }
    if config.get('prompt'):
        payload["messages"].append({"role": "system", "content": config['prompt']})
    payload["messages"].append({"role": "user", "content": content})
    r = requests.post(base_url + "/chat/completions", headers=headers, data=json.dumps(payload), timeout=timeout)
    r.raise_for_status()
    text = r.json().get("choices", [{}])[0].get("message", {}).get("content", '')
    return text

if __name__ == "__main__":
    folder = os.path.join(file_dir, "pro.yuketang.cn", "lesson", "1529274209982060032")
    if os.path.exists(os.path.join(folder, "problems.txt")):
        with open(os.path.join(folder, "problems.txt"), "r", encoding="utf-8") as f:
            problems = ast.literal_eval(f.read().strip())
    else:
        problems = {}
    reply = LLMManager().generateAnswer(folder)
    reply_text = "LLM答案列表:"
    for key in problems.keys():
        reply_text += "\n" + "-"*20
        problemType = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}.get(problems[key]['problemType'], "其它题型")
        reply_text += f"\nPPT: 第{key}页 {problemType} {format(float(problems[key].get('score', 0))/100.0, '.15f').rstrip('0').rstrip('.') or '0'}分"
        if reply['best_answer'].get(key):
            reply_text += f"\n最佳答案: {reply['best_answer'][key]}\n所有答案:"
            for r in reply["result"]:
                if r["answer_dict"].get(key):
                    reply_text += f"\n[{r['score']}, {r['usedTime']}] {r['name']}: {r['answer_dict'][key]}"
        else:
            reply_text += f"\n无答案"
    print(reply_text)
