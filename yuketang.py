import asyncio
import websockets
import json
import requests
import os
import time
import re
import ast
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from weakref import WeakValueDictionary
from random import randint
from send import SendManager
from llm import LLMManager, models as llm_models, normalize_page_answer
from util import *

current_dir = os.path.dirname(os.path.abspath(__file__))
home_dir = os.environ.get("YUKETANG_HOME", current_dir)
data_dir = os.path.join(home_dir, "data")
os.makedirs(data_dir, exist_ok=True)
cookie_dir = os.path.join(data_dir, "cookie")
token_dir = os.path.join(data_dir, "token")
qr_dir = os.path.join(data_dir, "qr")
file_dir = os.path.join(data_dir, "file")
for path in (cookie_dir, token_dir, qr_dir, file_dir):
    os.makedirs(path, exist_ok=True)
os.chdir(home_dir)

with open('config.json', 'r', encoding='utf-8') as f:
    config = json.load(f)

timeout = config['yuketang']['timeout']
users = config['yuketang']['users']

_FETCH_LOCKS: dict[int, WeakValueDictionary] = {}

def _get_fetch_lock(att, index):
    key = str(att)
    fetch_lock = _FETCH_LOCKS.get(index)
    if fetch_lock is None:
        fetch_lock = WeakValueDictionary()
        _FETCH_LOCKS[index] = fetch_lock

    lock = fetch_lock.get(key)
    if lock is None:
        lock = asyncio.Lock()
        fetch_lock[key] = lock

    return lock

_exam_tasks = {}
_exam_retry_after = {}

class yuketang:
    def __init__(self, yt_config, idx):
        self.idx = idx
        self.cookie = ''
        self.cookieTime = ''
        self.username = ''
        self.lessonIdNewList = []
        self.examIdNewList = []
        self.lessonIdDict = {}
        self.examIdDict = {}
        self.courseList = []
        self.announcementTask = None
        self.poll_task = None
        self.poll_started = False
        self.poll_authenticated = False
        self.checking_classes = set()
        self.failed_classes = set()
        self.pending_exams = set()
        self.name = yt_config['name']
        self.domain = yt_config['domain']
        self.services = yt_config.get('services', [])
        self.lessonConfig = {
            **{
                "classroomWhiteList": [],
                "classroomBlackList": [],
                "classroomStartTimeDict": {},
                "locationCheckin": False,
                "autoReadAnnouncements": False,
                "llm": False,
                "an": False,
                "ppt": False,
                "si": False,
            },
            **yt_config.get("lesson", {})
        }
        self.examConfig = {
            **{
                "classroomWhiteList": [],
                "llm": False,
                "an": False,
                "paper": False,
                "isMaster": False,
                "isSlave": False,
                "x_access_token": ""
            },
            **yt_config.get("exam", {})
        }
        self.otherConfig = {
            **{
                "classroomCodeList": []
            },
            **yt_config.get("other", {})
        }
        self.msgmgr = SendManager(f"[{self.name}]\n", self.services)
        self.ua = "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36"

    async def get_cookie(self):
        flag = 0
        qr_filename = os.path.join(qr_dir, f"qrcode_{sanitize_filename(self.name)}.jpg")
        cookie_filename = os.path.join(cookie_dir, f"cookie_{sanitize_filename(self.name)}.txt")
        def read_cookie():
            with open(cookie_filename, "r", encoding="utf-8") as f:
                lines = f.readlines()
            self.cookie = lines[0].strip()
            self.cookieTime = convert_date(int(lines[1].strip())) if len(lines) > 1 else ''
            self.username = lines[2].strip() if len(lines) > 2 else ''
            self.msgmgr = SendManager(f"[{self.name}] {self.username}\n", self.services)
        while True:
            if not os.path.exists(cookie_filename):
                flag = 1
                await asyncio.to_thread(self.msgmgr.sendMsg, "正在第一次获取登录cookie, 请微信扫码")
                await self.ws_controller(self.ws_login, retries=1000, delay=1)
            if not self.cookie:
                flag = 1
                read_cookie()
            if self.cookieTime and not check_time(self.cookieTime, 0):
                flag = 1
                await asyncio.to_thread(self.msgmgr.sendMsg, "cookie已失效, 请重新扫码")
                await self.ws_controller(self.ws_login, retries=1000, delay=1)
                read_cookie()
                continue
            elif self.cookieTime and (not check_time(self.cookieTime, 2880) and datetime.now().minute < 5 or not check_time(self.cookieTime, 120)):
                flag = 1
                await asyncio.to_thread(self.msgmgr.sendMsg, f"cookie有效至{self.cookieTime}, 即将失效, 请重新扫码")
                await self.ws_controller(self.ws_login, retries=0, delay=1)
                read_cookie()
                continue
            code = await asyncio.to_thread(self.check_yuketang_cookie)
            if code == 1:
                flag = 1
                await asyncio.to_thread(self.msgmgr.sendMsg, "cookie已失效, 请重新扫码")
                await self.ws_controller(self.ws_login, retries=1000, delay=1)
                read_cookie()
            elif code == 0:
                if self.cookieTime and flag == 1 and check_time(self.cookieTime, 2880):
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"cookie有效至{self.cookieTime}")
                elif self.cookieTime and flag == 1:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"cookie有效至{self.cookieTime}, 即将失效, 下个小时初注意扫码")
                elif flag == 1:
                    await asyncio.to_thread(self.msgmgr.sendMsg, "cookie有效, 有效期未知")
                if not self.username:
                    await asyncio.to_thread(self.get_username)
                if os.path.exists(qr_filename):
                    try:
                        os.remove(qr_filename)
                    except Exception:
                        pass
                break
            else:
                await asyncio.sleep(30)

    def get_username(self):
        url = f"https://{self.domain}/v2/api/web/userinfo"
        headers = {
            "referer": f"https://{self.domain}/v2/web/index",
            "User-Agent": self.ua,
            "cookie": self.cookie
        }
        try:
            res = requests.get(url, headers=headers, timeout=timeout)
            name = res.json()['data'][0]['name']
            self.username = name
            self.msgmgr = SendManager(f"[{self.name}] {self.username}\n", self.services)
        except Exception as e:
            print(f"获取用户信息失败: {e}")

    def login_yuketang(self, UserID, Auth):
        url = f"https://{self.domain}/pc/web_login"
        data = {
            "UserID": UserID,
            "Auth": Auth
        }
        headers = {
            "referer" : f"https://{self.domain}/web?next=/v2/web/index&type=3",
            "User-Agent" : self.ua,
            "Content-Type" : "application/json"
        }
        try:
            res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
        except Exception as e:
            print(f"登录失败: {e}")
            return
        cookies = res.cookies
        self.cookie = ""
        for k, v in cookies.items():
            self.cookie += f'{k}={v};'
        date = cookie_date(res)
        self.get_username()
        content = f'{self.cookie}\n{date}\n{self.username}'
        self.cookieTime = convert_date(int(date))
        with open(os.path.join(cookie_dir, f"cookie_{sanitize_filename(self.name)}.txt"), "w", encoding="utf-8") as f:
            f.write(content)

    def check_yuketang_cookie(self):
        url = f"https://{self.domain}/api/v3/user/basic-info"
        headers = {
            "referer": f"https://{self.domain}/web?next=/v2/web/index&type=3",
            "User-Agent": self.ua,
            "cookie": self.cookie
        }
        try:
            res = requests.get(url=url, headers=headers, timeout=timeout).json()
            if res.get("code") == 0:
                return 0
            return 1
        except:
            return 2

    def set_authorization(self, res, lessonId):
        if res.headers.get("Set-Auth") is not None:
            self.lessonIdDict[lessonId]['Authorization'] = "Bearer " + res.headers.get("Set-Auth")

    def join_classroom(self):
        classroomCodeList_del = []
        for classroomCode in self.otherConfig['classroomCodeList']:
            if len(classroomCode) == 5:
                data = {"source": 14, "inviteCode": classroomCode}
                url = f"https://{self.domain}/api/v3/lesson/notkn/checkin"
                headers = {
                    "cookie" : self.cookie,
                    "Content-Type" : "application/json"
                }
                try:
                    res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
                except:
                    continue
                if res.json().get("msg", "") == "OK":
                    self.msgmgr.sendMsg(f"课堂暗号{classroomCode}使用成功, 正在上课")
                    classroomCodeList_del.append(classroomCode)
                elif res.json().get("msg", "") == "LESSON_END_JOIN":
                    self.msgmgr.sendMsg(f"课堂暗号{classroomCode}使用成功, 课堂已结束")
                    classroomCodeList_del.append(classroomCode)
                elif res.json().get("msg", "") == "LESSON_INVITE_CODE_TIMEOUT":
                    self.msgmgr.sendMsg(f"课堂暗号{classroomCode}不存在")
                    classroomCodeList_del.append(classroomCode)
                # else:
                #    self.msgmgr.sendMsg(f"课堂暗号{classroomCode}使用失败")
            elif len(classroomCode) == 6:
                data = {"id": classroomCode}
                url = f"https://{self.domain}/v/course_meta/join_classroom"
                headers = {
                    "cookie": self.cookie,
                    "x-csrftoken": self.cookie.split("csrftoken=")[1].split(";")[0],
                    "Content-Type": "application/json"
                }
                try:
                    res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
                except:
                    continue
                if res.json().get("success", False) == True:
                    self.msgmgr.sendMsg(f"班级邀请码{classroomCode}使用成功")
                    classroomCodeList_del.append(classroomCode)
                elif "班级邀请码或课堂暗号不存在" in res.json().get("msg", ""):
                    self.msgmgr.sendMsg(f"班级邀请码{classroomCode}不存在")
                    classroomCodeList_del.append(classroomCode)
                # else:
                #    self.msgmgr.sendMsg(f"班级邀请码{classroomCode}使用失败")
            else:
                self.msgmgr.sendMsg(f"班级邀请码/课堂暗号{classroomCode}格式错误")
                classroomCodeList_del.append(classroomCode)
                continue
        self.otherConfig['classroomCodeList'] = list(set(self.otherConfig['classroomCodeList']) - set(classroomCodeList_del))

    def get_lesson_info(self, lessonId):
        url = f"https://{self.domain}/api/v3/lesson/basic-info"
        headers = {
            "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
            "User-Agent": self.ua,
            "cookie": self.cookie,
            "Authorization": self.lessonIdDict[lessonId]['Authorization']
        }
        try:
            res = requests.get(url=url, headers=headers, timeout=timeout)
        except:
            return
        self.set_authorization(res, lessonId)
        classroomName = self.lessonIdDict[lessonId]['classroomName']
        self.lessonIdDict[lessonId]['header'] = f"PPT编号: {self.lessonIdDict[lessonId].get('presentation', '待获取')}\n班级: {classroomName}\n"
        try:
            self.lessonIdDict[lessonId]['title'] = res.json()['data']['title']
            self.lessonIdDict[lessonId]['header'] += f"标题: {self.lessonIdDict[lessonId]['title']}\n教师: {res.json()['data']['teacher']['name']}\n开始时间: {convert_date(res.json()['data']['startTime'])}"
        except:
            self.lessonIdDict[lessonId]['title'] = '未知标题'
            self.lessonIdDict[lessonId]['header'] += f"标题: 获取失败\n教师: 获取失败\n开始时间: 获取失败"

    def get_lesson(self):
        to_close_ids = []
        self.lessonIdNewList = []
        url = f"https://{self.domain}/api/v3/classroom/on-lesson-upcoming-exam"
        headers = {
            "referer": f"https://{self.domain}/web?next=/v2/web/index&type=3",
            "User-Agent": self.ua,
            "cookie": self.cookie
        }
        try:
            data = requests.get(url=url, headers=headers, timeout=timeout).json()['data']

            for item in data['onLessonClassrooms']:
                if (self.lessonConfig['classroomWhiteList'] and item['classroomName'] not in self.lessonConfig['classroomWhiteList']) or item['classroomName'] in self.lessonConfig['classroomBlackList'] or (self.lessonConfig['classroomStartTimeDict'] and item['classroomName'] in self.lessonConfig['classroomStartTimeDict'] and not check_time2(self.lessonConfig['classroomStartTimeDict'][item['classroomName']])):
                    continue
                lessonId = item['lessonId']
                if lessonId not in self.lessonIdDict:
                    self.lessonIdNewList.append(lessonId)
                    self.lessonIdDict[lessonId] = {}
                    self.lessonIdDict[lessonId]['startTime'] = time.time()
                    self.lessonIdDict[lessonId]['classroomName'] = item['classroomName']
                self.lessonIdDict[lessonId]['active'] = '1'

            to_delete = [lessonId for lessonId, details in self.lessonIdDict.items() if details.get('active', '0') != '1']
            to_close_ids.extend(to_delete)

            for lessonId in self.lessonIdDict:
                self.lessonIdDict[lessonId]['active'] = '0'

            return (bool(self.lessonIdNewList), to_close_ids)
        except:
            return (False, [])

    def checkin_lesson(self):
        newList = self.lessonIdNewList.copy()
        for lessonId in newList:
            url = f"https://{self.domain}/api/v3/lesson/checkin"
            headers = {
                "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
                "User-Agent": self.ua,
                "Content-Type": "application/json; charset=utf-8",
                "cookie": self.cookie
            }
            data = {
                "source": 5,
                "lessonId": lessonId
            }
            try:
                res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
            except:
                continue
            self.set_authorization(res, lessonId)
            self.get_lesson_info(lessonId)
            try:
                self.lessonIdDict[lessonId]['Auth'] = res.json()['data']['lessonToken']
                self.lessonIdDict[lessonId]['userid'] = res.json()['data']['identityId']
            except:
                self.lessonIdDict[lessonId]['Auth'] = ''
                self.lessonIdDict[lessonId]['userid'] = ''
            checkin_status = res.json()['msg']
            if checkin_status == 'OK':
                self.msgmgr.sendMsg(f"{self.lessonIdDict[lessonId]['header']}\n消息: 签到成功")
            elif checkin_status == 'LESSON_END':
                self.msgmgr.sendMsg(f"{self.lessonIdDict[lessonId]['header']}\n消息: 课程已结束")
            else:
                self.msgmgr.sendMsg(f"{self.lessonIdDict[lessonId]['header']}\n消息: 签到失败")

    async def checkin_location(self, lessonId):
        lesson = self.lessonIdDict[lessonId]
        url = f"https://{self.domain}/api/v3/lesson/location-checkin"
        headers = {
            "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
            "User-Agent": self.ua,
            "cookie": self.cookie,
            "Authorization": lesson["Authorization"],
        }

        def request(action, payload=None):
            response = requests.request(
                "POST" if payload is not None else "GET",
                f"{url}/{action}", headers=headers, json=payload, timeout=timeout,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("code") != 0:
                raise RuntimeError(result.get("msg", f"位置签到{action}失败"))
            if response.headers.get("Set-Auth"):
                headers["Authorization"] = "Bearer " + response.headers["Set-Auth"]
                lesson["Authorization"] = headers["Authorization"]
            return result.get("data")

        try:
            status = await asyncio.to_thread(request, "eligibility")
            if not isinstance(status, dict) or not status:
                raise RuntimeError("服务端未返回有效的签到状态，请在雨课堂查看")
            if status.get("signed"):
                return True
            if not status.get("needLocationSignIn"):
                return False
            if not status.get("canSign"):
                await asyncio.to_thread(
                    self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 当前不能位置签到：{status.get('reason', '服务端不允许')}"
                )
                return False

            session = status["session"]
            payload = {
                "lat": str(session["centerLat"]),
                "lng": str(session["centerLng"]),
                "lessonId": lessonId,
                "source": 27,
                "address": session.get("locationName", ""),
            }
            await asyncio.to_thread(request, "submit", payload)
            await asyncio.to_thread(
                self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 位置签到已提交（{payload['address']}）"
            )
            return True
        except (requests.RequestException, KeyError, TypeError, RuntimeError) as exc:
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 位置签到未完成：{exc}")
            return False

    def get_course_list(self):
        url = f"https://{self.domain}/v2/api/web/courses/list?identity=2"
        headers = {
            "referer": f"https://{self.domain}/v2/web/index",
            "User-Agent": self.ua,
            "Content-Type": "application/json; charset=utf-8",
            "cookie": self.cookie
        }
        try:
            courseList = requests.get(url, headers=headers, timeout=timeout).json()['data']['list']
            return courseList
        except:
            return []

    def get_announcement_page(self, classroomId, page):
        url = f"https://{self.domain}/v2/api/web/logs/learn/{classroomId}"
        headers = {
            "User-Agent": self.ua,
            "Content-Type": "application/json; charset=utf-8",
            "cookie": self.cookie
        }
        response = requests.get(
            url,
            # actype=9 的公告列表同时包含旧版 type=6 和新版 type=9。
            params={"actype": 9, "page": page, "offset": 20, "sort": -1},
            headers=headers,
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()["data"]
        return data["activities"], data["has_more"]

    def get_announcements(self, classroomId, *, read=False):
        announcements = {}
        seen = set()
        page = 0
        while True:
            rows, hasMore = self.get_announcement_page(classroomId, page)
            previousCount = len(seen)
            for row in rows:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                if row.get("type") in (6, 9) and row.get("hasRead") is read:
                    announcements[row["type"], str(row["courseware_id"])] = row
            if not hasMore:
                return list(announcements.values())
            if len(seen) == previousCount:
                raise RuntimeError("公告列表分页没有前进")
            page += 1

    def read_announcement(self, classroomId, universityId, announcement):
        base = f"https://{self.domain}"
        noticeId = announcement["courseware_id"]
        legacy = announcement["type"] == 6
        params = {"classroom_id": classroomId}
        headers = {
            "User-Agent": self.ua,
            "cookie": self.cookie,
            "referer": f"{base}/v2/web/noticeView/{classroomId}/{noticeId}",
        }
        if legacy:
            url = f"{base}/v2/api/web/link/notice"
            params.update(notice_id=noticeId, is_teacher=0)
            headers["referer"] += "?identity=0"
        else:
            url = f"{base}/v/discussion/v2/topic/{noticeId}/"
            headers.update({
                "xtbz": "ykt",
                "university-id": str(universityId),
                "uv-id": str(universityId),
                "Xt-Agent": "web",
                "X-Client": "web",
                "classroom-id": str(classroomId),
            })
        try:
            response = requests.get(url, params=params, headers=headers, timeout=timeout)
            response.raise_for_status()
            result = response.json()
            if legacy:
                return result["errcode"] == 0 and bool(result["data"])
            return result["success"] is True and str(result["data"]["data"]["topic"]["id"]) == str(noticeId)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            self.msgmgr.sendMsg(f"公告 {noticeId} 读取失败: {exc}")
            return False

    def sync_announcement_read_status(self, classroomId, universityId, announcements):
        with ThreadPoolExecutor(max_workers=5) as executor:
            opened = list(executor.map(
                lambda announcement: self.read_announcement(classroomId, universityId, announcement),
                announcements,
            ))
        confirmed = {
            (row["id"], str(row["courseware_id"]))
            for row in self.get_announcements(classroomId, read=True)
        }
        return sum(
            wasOpened and (announcement["id"], str(announcement["courseware_id"])) in confirmed
            for announcement, wasOpened in zip(announcements, opened)
        )

    def read_unread_announcements(self, courseList):
        whitelist = self.lessonConfig["classroomWhiteList"]
        blacklist = self.lessonConfig["classroomBlackList"]
        for course in courseList:
            name = course.get("name")
            if not name or (whitelist and name not in whitelist) or name in blacklist:
                continue
            try:
                announcements = self.get_announcements(course["classroom_id"])
                if not announcements:
                    continue
                universityId = (course.get("course") or {}).get("university_id", 0)
                readCount = self.sync_announcement_read_status(
                    course["classroom_id"], universityId, announcements
                )
                self.msgmgr.sendMsg(f"{name} 已读公告 {readCount}/{len(announcements)} 条")
            except Exception as exc:
                self.msgmgr.sendMsg(f"{name} 公告已读失败: {exc}")

    async def poll_announcements(self):
        nextCheck = time.monotonic()
        while True:
            try:
                await asyncio.to_thread(self.read_unread_announcements, self.courseList)
            except Exception as exc:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"公告检查失败: {exc}")

            # 按首次检查时间计时，跳过上次扫描期间错过的轮次。
            now = time.monotonic()
            while nextCheck <= now:
                nextCheck += 10 * 60
            await asyncio.sleep(nextCheck - now)

    def get_exam_info(self, examId, classroomId):
        url = f"https://{self.domain}/v/exam/cover?exam_id={examId}&classroom_id={classroomId}"
        headers = {
            "referer": f"https://{self.domain}/v2/web/exam/{classroomId}/{examId}",
            "User-Agent": self.ua,
            "Content-Type": "application/json; charset=utf-8",
            "cookie": self.cookie
        }
        try:
            r = requests.get(url=url, headers=headers, timeout=timeout).json()
            if r.get('status', -1) == 200: return r
            return {}
        except:
            return {}

    def get_exam_list(self, classroomId):
        url = f"https://{self.domain}/v2/api/web/logs/learn/{classroomId}"
        headers = {"User-Agent": self.ua, "cookie": self.cookie}
        exams = {}
        page = 0
        while True:
            params = {"actype": 5, "page": page, "offset": 100, "sort": -1}
            data = requests.get(url, params=params, headers=headers, timeout=timeout).json()["data"]
            previous = len(exams)
            for row in data["activities"]:
                exams.setdefault(row["courseware_id"], row)
            if not data.get("has_more"):
                return exams
            if len(exams) == previous:
                raise ValueError("考试列表分页没有前进")
            page += 1

    async def get_exam(self, courseList):
        self.examIdNewList = []
        ready = []
        self.pending_exams.clear()
        self.failed_classes.clear()
        courses = [course for course in courseList if course['name'] in self.examConfig['classroomWhiteList']]
        self.checking_classes = {str(course['classroom_id']) for course in courses}
        for course in courses:
            classroomId = course['classroom_id']
            try:
                exams = await asyncio.to_thread(self.get_exam_list, classroomId)
                for examId, old in list(self.examIdDict.items()):
                    if old['classroom_id'] != classroomId: continue
                    status = exams.get(examId, {}).get('status')
                    if status not in (0, 1) or (status == 0 and old['active'] == '1'):
                        del self.examIdDict[examId]
                for examId, exam in exams.items():
                    if exam['status'] not in (0, 1): continue
                    if exam['status'] == 1:
                        self.pending_exams.add((str(examId), str(classroomId)))
                    if examId in self.examIdDict and self.examIdDict[examId]['classroom_id'] != classroomId:
                        continue
                    text = ''
                    if examId not in self.examIdDict:
                        info = await asyncio.to_thread(self.get_exam_info, examId, course['classroom_id'])
                        data = info.get('data', {})
                        if not data: continue
                        self.examIdDict[examId] = {
                            'cover': info,
                            'cookie': "x_access_token=" + self.examConfig['x_access_token'] if self.examConfig['x_access_token'] else '',
                            'cookie_timestamp': 0,
                            'classroom_id': classroomId,
                            'classroom_name': course['name'],
                            'course_name': course['course']['name'],
                            'teacher': course['teacher']['name'],
                            'create_time': exam['create_time'],
                            'title': exam['title'],
                            'limit': exam['limit'],
                            'deadline': exam['deadline'],
                            'total_score': exam['total_score'],
                            'problem_count': exam['problem_count'],
                            'online_proctor': exam['online_proctor'],
                            'description': data['description'],
                            'show_score': data['show_score'],
                            'show_score_time': data['show_score_time'],
                            'start_time': data['start_time'],
                            'limit_early_submission': data['limit_early_submission'],
                            'limit_early_submission_time': data['limit_early_submission_time'],
                            'identity_auth': data['identity_auth'],
                            'max_retry': data['max_retry'],
                            'way_of_score': data['way_of_score'],
                            'web_random_take_face_photo': data['web_random_take_face_photo'],
                            'page_switch_detection': data['page_switch_detection'],
                            'screen_capture': data['face_auth_status'].get('screen_capture', 0),
                            'max_screen_cuts_num': data['max_screen_cuts_num'],
                            'is_manual_review': data['is_manual_review'],
                            'en_copy': data['en_copy'],
                            'en_crypt': data['en_crypt'],
                            'force_confirm': data['force_confirm'],
                            'active': '0'
                        }
                        if exam['status'] == 0:
                            text = "您有一门考试待开始"
                    if exam['status'] == 1 and self.examIdDict[examId]['active'] == '0':
                        text = "您有一门考试正在进行中"
                        self.examIdNewList.append(examId)
                        self.examIdDict[examId]['active'] = '1'
                    if text:
                        text += f"\n试卷编号: {examId}\n课程: {self.examIdDict[examId]['course_name']}\n教师: {self.examIdDict[examId]['teacher']}\n标题: {self.examIdDict[examId]['title']}\n发布时间: {convert_date(self.examIdDict[examId]['create_time'])}\n总分: {self.examIdDict[examId]['total_score']} 分\n题目数量: {self.examIdDict[examId]['problem_count']} 道\n考试时长: {str(self.examIdDict[examId]['limit'] // 60) + ' 分钟' if self.examIdDict[examId]['limit'] > 0 else '不限'}\n开始时间: {convert_date(self.examIdDict[examId]['start_time'])}\n截止时间: {convert_date(self.examIdDict[examId]['deadline']) if self.examIdDict[examId]['deadline'] > 0 else '无'}\n考试说明: {self.examIdDict[examId]['description'] or '无'}\n作答次数: {self.examIdDict[examId]['max_retry'] if self.examIdDict[examId]['max_retry'] > 0 else '不限'} 次"
                        if self.examIdDict[examId]['max_retry'] != 1:
                            if self.examIdDict[examId]['way_of_score'] == 1:
                                text += "\n评分方式: 取最高成绩"
                            else:
                                text += "\n评分方式: 取最后一次成绩"
                        if self.examIdDict[examId]['limit_early_submission']:
                            text += f"\n是否限制提前交卷: 是, 考试前 {self.examIdDict[examId]['limit_early_submission_time']} 分钟内不可交卷"
                        else:
                            text += "\n是否限制提前交卷: 否"
                        if self.examIdDict[examId]['online_proctor'] == 1:
                            text += f"\n在线监考: 启用\n身份认证: {'启用' if self.examIdDict[examId]['identity_auth'] == 1 else '未启用'}\n面部随机拍照: {'启用' if self.examIdDict[examId]['web_random_take_face_photo'] == 1 else '未启用'}\n电脑桌面截屏: {'启用' if self.examIdDict[examId]['screen_capture'] == 1 else '未启用'}\n考前身份人工审核: {'启用' if self.examIdDict[examId]['is_manual_review'] == 1 else '未启用'}"
                            if self.examIdDict[examId]['page_switch_detection'] == 1:
                                text += "\n页面切换检测: 启用"
                                if self.examIdDict[examId]['max_screen_cuts_num'] > 0:
                                    text += f", 离开作答界面 {self.examIdDict[examId]['max_screen_cuts_num']} 次, 系统自动收卷"
                                else:
                                    text += ", 离开作答界面次数不限"
                            else:
                                text += "\n页面切换检测: 未启用"
                        else:
                            text += "\n在线监考: 未启用"
                        if self.examIdDict[examId]['show_score']:
                            text += "\n成绩公布时间: 提交后立即显示"
                        elif self.examIdDict[examId]['show_score_time'] > 0:
                            text += f"\n成绩公布时间: {convert_date(self.examIdDict[examId]['show_score_time'])}"
                        else:
                            text += "\n成绩公布时间: 不显示成绩"
                        text += f"\n是否允许复制粘贴: {'是' if self.examIdDict[examId]['en_copy'] else '否'}\n是否强制确认: {'是' if self.examIdDict[examId]['force_confirm'] else '否'}\n试卷加密: {'是' if self.examIdDict[examId]['en_crypt'] else '否'}"
                        await asyncio.to_thread(self.msgmgr.sendMsg, text)
                    if exam['status'] == 1 and "problems" in self.examIdDict[examId]:
                        ready.append(examId)
                        self.pending_exams.discard((str(examId), str(classroomId)))
            except Exception as exc:
                self.failed_classes.add(str(classroomId))
                await asyncio.to_thread(self.msgmgr.sendMsg, f"班级 {course['name']} 检查考试失败: {exc}")
            finally:
                self.checking_classes.discard(str(classroomId))
        return ready

    async def get_master_answers(self, examId):
        exam = self.examIdDict[examId]
        problems = exam["problems"]
        saved = await self.get_cache_answer(examId)
        if saved is None or self.examIdDict.get(examId) is not exam or exam["problems"] is not problems: return None
        shared = {}
        for pid, answer in saved.items():
            item = problems.get(pid)
            if not item: continue
            value = map_answer(item, answer, reverse=True)
            if value:
                shared[item["sync_key"]] = value
        return shared

    async def sync_exam(self, examId, masters=(), blocked=False):
        exam = self.examIdDict[examId]
        missing = exam.get("missing")
        if missing:
            cached = await exam_answers(exam["scope"], missing, self.msgmgr.sendMsg, wait=False)
            if self.examIdDict.get(examId) is not exam: return
            if cached:
                await self.update_exam_answers(examId, cached, cached.keys())
                for key, result in cached.items():
                    if complete_answer(result):
                        missing.pop(key, None)

        if not self.examConfig["an"] or self.examIdDict.get(examId) is not exam: return
        if not self.examConfig["isSlave"]:
            masters, blocked = (), False
        updates = {} if blocked else exam["model_updates"]
        if updates or masters:
            await self.answer_exam(examId, updates, masters)

    def generate_xuetangx_token(self, examId):
        url = f"https://{self.domain}/v/exam/gen_token"
        headers = {
            "cookie": self.cookie,
            "User-Agent": self.ua
        }
        data = {
            "exam_id": examId,
            "classroom_id": self.examIdDict[examId]['classroom_id']
        }
        try:
            r = requests.post(url, headers=headers, json=data, timeout=timeout).json()['data']
            return r
        except:
            return None

    def check_xuetangx_cookie(self, examId):
        url = f"https://examination.xuetangx.com/exam_room/refresh_time?exam_id={examId}"
        headers = {
            "cookie": self.examIdDict[examId]['cookie'],
            "User-Agent": self.ua
        }
        try:
            r = requests.get(url, headers=headers, timeout=timeout).json()
            return int(r['errcode']) == 0
        except:
            return False

    async def login_xuetangx(self, examId):
        async with _get_fetch_lock(self.idx, 3):  # 同一用户串行, 跨用户并行
            if examId not in self.examIdDict: return
            exam = self.examIdDict[examId]
            if self.examConfig['x_access_token']: return
            if exam['cookie'] and exam['cookie_timestamp'] > time.time() + 600:
                if await asyncio.to_thread(self.check_xuetangx_cookie, examId): return
                if self.examIdDict.get(examId) is not exam: return
            await asyncio.sleep(5)
            if self.examIdDict.get(examId) is not exam: return
            exam['cookie'] = ''
            exam['cookie_timestamp'] = 0
            data = await asyncio.to_thread(self.generate_xuetangx_token, examId)
            if not data or self.examIdDict.get(examId) is not exam: return
            token = data["token"]
            userId = data["user_id"]
            url = "https://examination.xuetangx.com/login"
            headers = {
                "User-Agent": self.ua
            }
            params = {
                "exam_id": examId,
                "user_id": userId,
                "crypt": token,
                "next": f"https://examination.xuetangx.com/exam/{examId}?isFrom=2",
                "language": "zh"
            }
            try:
                res = await asyncio.to_thread(requests.get, url, headers=headers, params=params, allow_redirects=True, timeout=timeout)
                cookie = res.history[0].headers['Set-Cookie']
                if self.examIdDict.get(examId) is not exam: return
                exam['cookie'] = cookie
                exam['cookie_timestamp'] = rfc1123_gmt_to_ts(cookie.split("expires=")[1].split(";")[0])
            except Exception as e:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 登录失败: {e}")

    async def fetch_paper(self, examId):
        async with _get_fetch_lock(self.idx, 4):  # 同一用户串行, 跨用户并行
            exam = self.examIdDict.get(examId)
            if not exam: return
            folder = Path(file_dir, self.domain, "exam", str(examId), str(exam["classroom_id"]))
            # 每个人只用本次实际获取的试卷，旧的共享 paper.json 不参与判断。
            await self.login_xuetangx(examId)
            if self.examIdDict.get(examId) is not exam: return
            url = f"https://examination.xuetangx.com/exam_room/show_paper?exam_id={examId}"
            headers = {
                "referer": f"https://examination.xuetangx.com/exam/{examId}?isFrom=2",
                "User-Agent": self.ua,
                "cookie": self.examIdDict[examId]['cookie']
            }
            res = await asyncio.to_thread(requests.get, url, headers=headers, timeout=timeout)
            info = res.json()
            if info.get("errcode") != 0:
                raise ValueError(info.get("errmsg") or "获取试卷失败")
            if self.examIdDict.get(examId) is not exam: return

            rows = list(paper_questions(info["data"]))
            if not rows: raise ValueError("试卷为空")
            questions = read_json(folder / "questions.json")
            rebuilt = set()
            local, results, required = {}, {}, {}
            occurrences = Counter()
            invalid = []
            ids = [int(p["ProblemID"]) if str(p.get("ProblemID")).isdigit() else None for p, _, _ in rows]
            counts = Counter(ids)
            for i, (pid, (_, q, _)) in enumerate(zip(ids, rows), 1):
                local[i] = q
                key = question_key(q)
                if key:
                    occurrences[key] += 1
                if not key or pid is None or counts[pid] > 1:
                    invalid.append(str(i))
                    continue
                base = questions.get(key)
                if not valid_question(base, key):
                    questions[key] = base = q
                    rebuilt.add(key)
                required[key] = base
                results[pid] = {
                    "number": i, "key": key, "sync_key": (key, occurrences[key]),
                    "problemType": q["ProblemType"], "limit": q.get("PollingCount", 1),
                    "blank_numbers": blank_numbers(q), "options": option_map(base["Options"], q["Options"])
                }
            # 登记首次题面前不让出事件循环。
            if rebuilt:
                # 原题面缺失时，旧答案字母失去参照。先使孤立的旧缓存失效，再登记新题面。
                path = folder / "model_results.json"
                cache = read_json(path)
                if rebuilt.intersection(cache):
                    write_json(path, {k: v for k, v in cache.items() if k not in rebuilt})
                write_json(folder / "questions.json", questions)
            exam.update(scope=folder, problems=results, model_updates={})

        async with _get_fetch_lock(self.idx, 5):  # 同一用户串行, 跨用户并行
            if self.examIdDict.get(examId) is not exam: return
            owner = sanitize_filename(self.name)[:32] + "-" + exam_digest([self.name, self.username, self.idx])[:10]
            personal = folder / "users" / owner
            if exam.get("max_retry", 1) != 1:
                personal = personal / str(time.time_ns())
            write_json(personal / "cover.json", exam["cover"])
            write_json(personal / "paper.json", info)
            lines = ["问题列表:"]
            if invalid:
                lines.append(f"题号异常、题型数据无效或只允许附件，跳过作答的题号：{', '.join(invalid)}")
            last_title = None
            for i, (p, q, title) in enumerate(rows, 1):
                if title and title != last_title:
                    lines.extend(["-" * 30, title])
                last_title = title
                block = question_lines(i, q)
                block[0] += f" {fmt_num(float(p.get('Score') or 0) * 100)}分"
                if q["ProblemType"] == 3:
                    block[0] += " 匿名投票" if p.get("Anonymous") else " 非匿名投票"
                lines.extend(["-" * 20, *block])
            await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷编号: {examId}\n" + "\n".join(lines))

            pdf = personal / (sanitize_filename(exam["title"].strip()) + ".pdf")
            with TemporaryDirectory(dir=personal) as tmp:
                await asyncio.to_thread(render_questions, Path(tmp), local, pdf, notify=self.msgmgr.sendMsg)
            if self.examConfig["paper"]:
                try:
                    await asyncio.to_thread(self.msgmgr.sendFile, str(pdf))
                except Exception as exc:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 推送失败: {exc}")

            if self.examIdDict.get(examId) is not exam: return
            if self.examConfig["llm"] and required:
                answers = await exam_answers(folder, required, self.msgmgr.sendMsg)
                if self.examIdDict.get(examId) is not exam: return
                exam["missing"] = {k: q for k, q in required.items() if not complete_answer(answers.get(k))}
                await self.update_exam_answers(examId, answers)
                if self.examIdDict.get(examId) is not exam: return
                if not self.examConfig["isSlave"]:
                    await self.answer_exam(examId)

    async def update_exam_answers(self, examId, answers, keys=None):
        exam = self.examIdDict[examId]
        lines = ["LLM答案列表:" if keys is None else "LLM补充答案:"]
        for pid, item in exam["problems"].items():
            if keys is not None and item["key"] not in keys: continue
            result = answers.get(item["key"])
            answer = map_answer(item, result["best"]) if result else None
            if answer and item["problemType"] == 4:
                # 补答只处理新得到的空位，避免覆盖上次写入后本人的改动。
                known = item.setdefault("model_blanks", set())
                answer = {k: v for k, v in answer.items() if k not in known}
                known.update(answer)
            if keys is not None and not answer: continue
            title = EXAM_TYPE_NAMES[item["problemType"]]
            lines.extend(["-" * 20, f"第{item['number']}题 {title}"])
            if not answer:
                lines.append("无答案")
                continue
            if self.examConfig["an"]:
                if item["problemType"] == 4:
                    exam["model_updates"][pid] = {**exam["model_updates"].get(pid, {}), **answer}
                else:
                    exam["model_updates"][pid] = answer
            lines.append(f"最佳答案: {answer}")
            for label, values in result.get("votes", []):
                lines.append(f"{label}: {map_answer(item, values)}")
        if len(lines) > 1:
            await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷编号: {examId}\n" + "\n".join(lines))

    async def get_cache_answer(self, examId):
        exam = self.examIdDict.get(examId)
        if exam is None: return None
        await self.login_xuetangx(examId)
        if self.examIdDict.get(examId) is not exam: return None
        url = f"https://examination.xuetangx.com/exam_room/cache_results?exam_id={examId}"
        headers = {
            "referer": f"https://examination.xuetangx.com/exam/{examId}?isFrom=2",
            "User-Agent": self.ua,
            "cookie": exam['cookie']
        }
        try:
            response = await asyncio.to_thread(requests.get, url, headers=headers, timeout=timeout)
            r = response.json()
            if r.get('errcode', -1) != 0:
                raise ValueError(r.get("errmsg") or "服务端未返回作答")
            return {int(row['problem_id']): row['result'] for row in r['data']['results'] if has_answer(row.get('result'))}
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 查询作答失败: {exc}")
            return None

    async def answer_exam(self, examId, updates=None, masters=()):
        exam = self.examIdDict.get(examId)
        if not self.examConfig["an"] or not exam or not exam.get("problems"): return
        problems = exam["problems"]
        async with _get_fetch_lock(self.idx, 6):  # 同一用户串行, 跨用户并行
            if updates is None:
                updates = exam["model_updates"]
            updates = updates.copy()
            if not updates and not masters: return
            url = 'https://examination.xuetangx.com/exam_room/answer_problem'
            headers = {
                "referer": f"https://examination.xuetangx.com/exam/{examId}?isFrom=2",
                "User-Agent": self.ua
            }
            for attempt in range(3):
                if self.examIdDict.get(examId) is not exam or problems is not exam["problems"]: return
                saved = await self.get_cache_answer(examId)
                if saved is None or self.examIdDict.get(examId) is not exam or problems is not exam["problems"]: return
                # 每次重试重新合并本人最新的空位和附件。
                results = []
                for pid, item in problems.items():
                    current = saved.get(pid)
                    answer = synced_answer(item, masters, current) or updates.get(pid)
                    if not answer: continue
                    if item["problemType"] == 4:
                        current = map_answer(item, current) or {}
                        answer = {**current, **answer}
                    elif item["problemType"] == 5:
                        if isinstance(current, dict):
                            answer = {**current, "content": answer["content"]}
                        elif current == answer["content"]:
                            continue
                    if equal_unordered(current, answer): continue
                    results.append({
                        "problem_id": pid, "result": answer,
                        "time": int(time.time() * 1000) - randint(1000, 20000)
                    })
                if not results: break
                headers["cookie"] = exam["cookie"]
                data = {"exam_id": examId, "record": [], "results": results}
                try:
                    res = await asyncio.to_thread(requests.post, url, headers=headers, json=data, timeout=timeout)
                    if res.json().get("errcode") == 0: break
                except (requests.RequestException, ValueError) as exc:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 作答保存失败: {exc}")
                    return
                if attempt < 2:
                    await asyncio.sleep(1)
            else:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 作答保存失败")
                return
            # 保存期间可能又补出了其他空位，只移除本次处理的答案。
            if problems is not exam["problems"]: return
            pending = exam["model_updates"]
            for pid, answer in updates.items():
                if pid not in pending: continue
                if pending[pid] == answer:
                    del pending[pid]
                elif problems[pid]["problemType"] == 4:
                    for number, value in answer.items():
                        if pending[pid].get(number) == value:
                            del pending[pid][number]

    async def fetch_presentation(self, lessonId, ppt_id):
        async with _get_fetch_lock(lessonId, 1):  # 同一 lessonId 串行, 跨 lessonId 并行
            await asyncio.sleep(5)
            if self.lessonIdDict.get(lessonId, {}).get('presentation', 0) != ppt_id: return
            if self.lessonIdDict[lessonId].get('presentation_status', False): return
            lesson = self.lessonIdDict[lessonId].copy()
            folder = os.path.join(file_dir, self.domain, "lesson", ppt_id)
            if os.path.exists(os.path.join(folder, "ppt.json")):
                with open(os.path.join(folder, "ppt.json"), "r", encoding="utf-8") as f:
                    info = json.load(f)
            else:
                url = f"https://{self.domain}/api/v3/lesson/presentation/fetch?presentation_id={ppt_id}"
                headers = {
                    "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
                    "User-Agent": self.ua,
                    "cookie": self.cookie,
                    "Authorization": lesson['Authorization']
                }
                res = await asyncio.to_thread(requests.get, url, headers=headers, timeout=timeout)
                self.set_authorization(res, lessonId)
                info = res.json()

            slides = info['data']['slides']
            problems = {}
            lesson['problems'] = {}
            lesson['covers'] = [slide['index'] for slide in slides if slide.get('cover') is not None]
            for slide in slides:
                if slide.get("problem") is not None:
                    lesson['problems'][slide['id']] = slide['problem']
                    lesson['problems'][slide['id']]['index'] = slide['index']
                    problems[slide['index']] = {"problemType": int(slide['problem']['problemType']), "option_keys": [opt['key'] for opt in slide['problem'].get('options', [])], "option_values": [opt['value'] for opt in slide['problem'].get('options', [])], "num_blanks": len(slide['problem'].get('blanks', [])), "pollingCount": int(slide['problem'].get('pollingCount', 1)), "score": float(slide['problem'].get('score', 0))}
                    if slide['problem']['body'] == '':
                        shapes = slide.get('shapes', [])
                        if shapes:
                            min_left_item = min(shapes, key=lambda item: item.get('Left', 9999999))
                            left_val = min_left_item.get('Left', 9999999)
                            if left_val != 9999999 and min_left_item.get('Text') is not None:
                                lesson['problems'][slide['id']]['body'] = min_left_item['Text'] or '未知问题'
                            else:
                                lesson['problems'][slide['id']]['body'] = '未知问题'
                        else:
                            lesson['problems'][slide['id']]['body'] = '未知问题'
                    problems[slide['index']]['body'] = lesson['problems'][slide['id']]['body'] if lesson['problems'][slide['id']]['body'] != '未知问题' else ''
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n{format_json_to_text(lesson['problems'], lesson.get('unlockedproblem', []))}")
            if self.lessonIdDict.get(lessonId, {}).get('presentation', 0) != ppt_id: return
            self.lessonIdDict[lessonId]['problems'] = lesson['problems']
            self.lessonIdDict[lessonId]['covers'] = lesson['covers']

        async with _get_fetch_lock(lessonId, 2):  # 同一 lessonId 串行, 跨 lessonId 并行
            if self.lessonIdDict.get(lessonId, {}).get('presentation', 0) != ppt_id: return
            if self.lessonIdDict[lessonId].get('presentation_status', False): return
            output_pdf_path = os.path.join(folder, sanitize_filename(lesson['classroomName'].strip() + "-" + lesson['title'].strip()) + ".pdf")
            if not os.path.exists(folder) or not os.path.exists(output_pdf_path):
                await asyncio.to_thread(clear_folder, folder)
                with open(os.path.join(folder, "ppt.json"), "w", encoding="utf-8") as f:
                    json.dump(info, f, ensure_ascii=False, indent=4)
                await asyncio.to_thread(download_images_to_folder, slides, folder)
                await asyncio.to_thread(images_to_pdf, folder, output_pdf_path)

            if self.lessonConfig['ppt']:
                if os.path.exists(output_pdf_path):
                    try:
                        await asyncio.to_thread(self.msgmgr.sendFile, output_pdf_path)
                    except:
                        await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: PPT推送失败")
                else:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 没有PPT")

            problems_keys = [int(k) for k in problems.keys()]
            if not os.path.exists(os.path.join(folder, "problems.txt")):
                if problems:
                    await asyncio.to_thread(concat_vertical_cv, folder, 0, 100, [], True)
                    await asyncio.to_thread(concat_vertical_cv, folder, 1, 100, [], True)
                    await asyncio.to_thread(concat_vertical_cv, folder, 2, 100, [], True)
                    await asyncio.to_thread(concat_vertical_cv, folder, 3, 100, problems_keys, True)
                    await asyncio.to_thread(concat_vertical_cv, folder, 4, 100, [], True)
                with open(os.path.join(folder, "problems.txt"), "w", encoding="utf-8") as f:
                    f.write(str(problems))

            reply = None
            if problems:
                if os.path.exists(os.path.join(folder, "reply.txt")):
                    with open(os.path.join(folder, "reply.txt"), "r", encoding="utf-8") as f:
                        reply = ast.literal_eval(f.read().strip())
                elif self.lessonConfig['llm']:
                    reply = await asyncio.to_thread(LLMManager().generateAnswer, folder)
                    if reply.get('best_answer', {}):
                        with open(os.path.join(folder, "reply.txt"), "w", encoding="utf-8") as f:
                            f.write(str(reply))
                    else:
                        reply = None
                if reply is not None:
                    reply_text = "LLM答案列表:"
                    for key in problems_keys:
                        reply_text += "\n" + "-"*20
                        problemType = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}.get(problems[key]['problemType'], "其它题型")
                        reply_text += f"\nPPT: 第{key}页 {problemType} {fmt_num(problems[key].get('score', 0))}分"
                        if reply['best_answer'].get(key):
                            if self.lessonIdDict.get(lessonId, {}).get('presentation', 0) == ppt_id:
                                problemId = next((pid for pid, prob in lesson['problems'].items() if prob.get('index') == key), None)
                                self.lessonIdDict[lessonId]['problems'][problemId]['llm_answer'] = reply['best_answer'][key]
                            reply_text += f"\n最佳答案: {reply['best_answer'][key]}\n所有答案:"
                            for r in reply["result"]:
                                if r["answer_dict"].get(key):
                                    reply_text += f"\n[{r['score']}, {r['usedTime']}] {r['name']}: {r['answer_dict'][key]}"
                        else:
                            reply_text += f"\n无答案"
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: {reply_text}")

            if self.lessonIdDict.get(lessonId, {}).get('presentation', 0) == ppt_id: self.lessonIdDict[lessonId]['presentation_status'] = True

    def answer_lesson(self, lessonId):
        url = f"https://{self.domain}/api/v3/lesson/problem/answer"
        headers = {
            "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
            "User-Agent": self.ua,
            "cookie": self.cookie,
            "Content-Type": "application/json",
            "Authorization": self.lessonIdDict[lessonId]['Authorization']
        }
        llm_answer = self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']].get('llm_answer')
        tp = self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['problemType']
        problemType = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}.get(tp, "其它题型")
        if llm_answer:
            answer = llm_answer
        else:
            if tp == 1: # 单选题
                answer = [self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['options'][0]['key']]
            elif tp == 2: # 多选题
                answer = [self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['options'][0]['key']]
            elif tp == 3: # 投票题
                answer = [self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['options'][0]['key']]
            elif tp == 4: # 填空题
                answer = [''] * len(self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['blanks'])
            elif tp == 5: # 主观题
                answer = ['']
            elif tp == 6: # 判断题
                answer = [self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['options'][0]['key']]
            else: # 其它题型
                answer = ['']
        data = {
            "dt": int(time.time() * 1000) - randint(1, 1000),
            "problemId": self.lessonIdDict[lessonId]['problemId'],
            "problemType": tp,
            "result": answer if tp != 5 else {"content": answer[0], "pics": [{"pic": "", "thumb": ""}]}
        }
        res = None
        try:
            retries = 3
            while retries > 0:
                res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
                if res.json().get('msg') != 'OK':
                    retries -= 1
                    time.sleep(1)
                else:
                    break
        except:
            pass
        if res is not None:
            self.set_authorization(res, lessonId)
        self.msgmgr.sendMsg(f"{self.lessonIdDict[lessonId]['header']}\nPPT: 第{self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['index']}页 {problemType} {fmt_num(self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']].get('score', 0))}分\n问题: {self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['body']}\n提交答案: {answer}")

    async def ws_controller(self, func, *args, retries=3, delay=10):
        attempt = 0
        while attempt <= retries:
            try:
                await func(*args)
                return  # 如果成功就直接返回
            except Exception:
                attempt += 1
                if attempt <= retries:
                    await asyncio.sleep(delay)
                    print(f"重试 ({attempt}/{retries})")

    async def ws_login(self):
        uri = f"wss://{self.domain}/wsapp/"
        async with websockets.connect(uri, ping_timeout=100, ping_interval=5) as websocket:
            # 发送 "hello" 消息以建立连接
            hello_message = {
                "op": "requestlogin",
                "role": "web",
                "version": 1.4,
                "type": "qrcode",
                "from": "web"
            }
            await websocket.send(json.dumps(hello_message))
            server_response = await recv_json(websocket)
            qr_filename = generate_qrcode(server_response['qrcode'], self.name)
            await asyncio.to_thread(self.msgmgr.sendImage, qr_filename)
            server_response = await asyncio.wait_for(recv_json(websocket), timeout=60)
            self.login_yuketang(server_response['UserID'], server_response['Auth'])

    async def ws_lesson(self, lessonId):
        flag_ppt = 1
        flag_si = 1
        fetch_task = None
        def del_dict():
            nonlocal flag_ppt, flag_si, fetch_task
            flag_ppt = 1
            flag_si = 1
            fetch_task = None
            keys_to_remove = ['presentation', 'presentation_status', 'si', 'unlockedproblem', 'covers', 'problems', 'problemId']
            for key in keys_to_remove:
                if self.lessonIdDict[lessonId].get(key) is not None:
                    del self.lessonIdDict[lessonId][key]
        del_dict()
        uri = f"wss://{self.domain}/wsapp/"
        location_checkin_task = None
        location_checkin_done = False
        pending_location_checks = 0

        async def run_location_checkin():
            nonlocal location_checkin_done, pending_location_checks
            while pending_location_checks:
                pending_location_checks -= 1
                if await self.checkin_location(lessonId):
                    location_checkin_done = True

        def schedule_location_checkin(*, notification=False):
            nonlocal location_checkin_task, pending_location_checks
            if not self.lessonConfig['locationCheckin']:
                return
            running = location_checkin_task is not None and not location_checkin_task.done()
            if not notification and (location_checkin_done or running):
                return
            pending_location_checks += 1
            if not running:
                location_checkin_task = asyncio.create_task(run_location_checkin())

        async def close_location_checkin():
            if location_checkin_task is not None and not location_checkin_task.done():
                location_checkin_task.cancel()
                await asyncio.gather(location_checkin_task, return_exceptions=True)

        async with websockets.connect(uri, ping_timeout=60, ping_interval=5) as websocket:
            # 发送 "hello" 消息以建立连接
            hello_message = {
                "op": "hello",
                "userid": self.lessonIdDict[lessonId]['userid'],
                "role": "student",
                "auth": self.lessonIdDict[lessonId]['Auth'],
                "lessonid": lessonId
            }
            await websocket.send(json.dumps(hello_message))
            self.lessonIdDict[lessonId]['websocket'] = websocket
            while True and time.time() - self.lessonIdDict[lessonId]['startTime'] < 36000:
                try:
                    server_response = await recv_json(websocket)
                except:
                    await close_location_checkin()
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 连接断开")
                    break
                op = server_response['op']
                if op in ["hello", "fetchtimeline"]:
                    schedule_location_checkin()
                    reversed_timeline = list(reversed(server_response['timeline']))
                    for item in reversed_timeline:
                        if 'pres' in item:
                            if flag_ppt == 0 and self.lessonIdDict[lessonId]['presentation'] != item['pres']:
                                del_dict()
                                await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 课件更新")
                            self.lessonIdDict[lessonId]['presentation'] = item['pres']
                            self.lessonIdDict[lessonId]['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {self.lessonIdDict[lessonId]['presentation']}\n", self.lessonIdDict[lessonId]['header'])
                            self.lessonIdDict[lessonId]['si'] = item['si']
                            break
                    if server_response.get('presentation'):
                        if flag_ppt == 0 and self.lessonIdDict[lessonId]['presentation'] != server_response['presentation']:
                            del_dict()
                            await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 课件更新")
                        self.lessonIdDict[lessonId]['presentation'] = server_response['presentation']
                        self.lessonIdDict[lessonId]['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {self.lessonIdDict[lessonId]['presentation']}\n", self.lessonIdDict[lessonId]['header'])
                    if server_response.get('slideindex'):
                        self.lessonIdDict[lessonId]['si'] = server_response['slideindex']
                    if server_response.get('unlockedproblem'):
                        self.lessonIdDict[lessonId]['unlockedproblem'] = server_response['unlockedproblem']
                elif op in ["showpresentation", "presentationupdated", "presentationcreated", "showfinished"]:
                    if server_response.get('presentation'):
                        if flag_ppt == 0 and self.lessonIdDict[lessonId]['presentation'] != server_response['presentation']:
                            del_dict()
                            await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 课件更新")
                        self.lessonIdDict[lessonId]['presentation'] = server_response['presentation']
                        self.lessonIdDict[lessonId]['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {self.lessonIdDict[lessonId]['presentation']}\n", self.lessonIdDict[lessonId]['header'])
                    if server_response.get('slideindex'):
                        self.lessonIdDict[lessonId]['si'] = server_response['slideindex']
                    if server_response.get('unlockedproblem'):
                        self.lessonIdDict[lessonId]['unlockedproblem'] = server_response['unlockedproblem']
                elif op in ["slidenav"]:
                    if server_response['slide'].get('pres'):
                        if flag_ppt == 0 and self.lessonIdDict[lessonId]['presentation'] != server_response['slide']['pres']:
                            del_dict()
                            await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 课件更新")
                        self.lessonIdDict[lessonId]['presentation'] = server_response['slide']['pres']
                        self.lessonIdDict[lessonId]['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {self.lessonIdDict[lessonId]['presentation']}\n", self.lessonIdDict[lessonId]['header'])
                    if server_response['slide'].get('si'):
                        self.lessonIdDict[lessonId]['si'] = server_response['slide']['si']
                    if server_response.get('unlockedproblem'):
                        self.lessonIdDict[lessonId]['unlockedproblem'] = server_response['unlockedproblem']
                elif op in ["unlockproblem", "extendtime"]:
                    if server_response['problem'].get('pres'):
                        if flag_ppt == 0 and self.lessonIdDict[lessonId]['presentation'] != server_response['problem']['pres']:
                            del_dict()
                            await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 课件更新")
                        self.lessonIdDict[lessonId]['presentation'] = server_response['problem']['pres']
                        self.lessonIdDict[lessonId]['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {self.lessonIdDict[lessonId]['presentation']}\n", self.lessonIdDict[lessonId]['header'])
                    if server_response['problem'].get('si'):
                        self.lessonIdDict[lessonId]['si'] = server_response['problem']['si']
                    if server_response.get('unlockedproblem'):
                        self.lessonIdDict[lessonId]['unlockedproblem'] = server_response['unlockedproblem']
                    self.lessonIdDict[lessonId]['problemId'] = server_response['problem']['prob']
                    problemType = {1: "单选题", 2: "多选题", 3: "投票题", 4: "填空题", 5: "主观题", 6: "判断题"}.get(self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['problemType'], "其它题型")
                    text_result = f"PPT: 第{self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['index']}页 {problemType} {fmt_num(self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']].get('score', 0))}分\n问题: {self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['body']}"
                    answer = self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']].get('llm_answer', [])
                    if 'options' in self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]:
                        for option in self.lessonIdDict[lessonId]['problems'][self.lessonIdDict[lessonId]['problemId']]['options']:
                            text_result += f"\n- {option['key']}: {option['value']}"
                    if answer not in [[], None, 'null']:
                        answer_text = ', '.join(answer)
                        text_result += f"\n答案: {answer_text}"
                    else:
                        text_result += "\n答案: 暂无"
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n解锁问题:\n{text_result}")
                    if self.lessonConfig['an']:
                        await asyncio.sleep(randint(5, 10))
                        await asyncio.to_thread(self.answer_lesson, lessonId)
                elif op in ["notification"]:
                    for item in server_response.get('notifications', []):
                        if item.get('code') == 'location_checkin_need_sign':
                            schedule_location_checkin(notification=True)
                elif op in ["lessonfinished"]:
                    await close_location_checkin()
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 下课了")
                    break
                if self.lessonIdDict[lessonId].get('presentation') is not None:
                    flag_ppt = 0
                    if not self.lessonIdDict[lessonId].get('presentation_status', False) and (fetch_task is None or fetch_task.done()):
                        fetch_task = asyncio.create_task(self.fetch_presentation(lessonId, self.lessonIdDict[lessonId]['presentation']))
                if flag_si == 1 and self.lessonIdDict[lessonId].get('si') is not None and self.lessonIdDict[lessonId].get('covers') is not None and self.lessonIdDict[lessonId]['si'] in self.lessonIdDict[lessonId]['covers']:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 正在播放PPT第{self.lessonIdDict[lessonId]['si']}页")
                    if self.lessonConfig['si']:
                        del self.lessonIdDict[lessonId]['si']
                    else:
                        flag_si = 0
            await close_location_checkin()
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{self.lessonIdDict[lessonId]['header']}\n消息: 连接关闭")
            del self.lessonIdDict[lessonId]

    async def attend_lesson(self):
        if not self.lessonIdNewList: return
        coros = [self.ws_lesson(lessonId) for lessonId in self.lessonIdNewList]
        self.lessonIdNewList = []
        results = await asyncio.gather(*coros, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                print(f"ws_lesson 任务异常: {r}")

    async def attend_exam(self):
        ids, self.examIdNewList = self.examIdNewList, []
        exams = {i: self.examIdDict[i] for i in ids if i in self.examIdDict}
        results = await asyncio.gather(*(self.fetch_paper(i) for i in exams), return_exceptions=True)
        for examId, result in zip(exams, results):
            if isinstance(result, Exception):
                await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 处理失败: {result}")
                if self.examIdDict.get(examId) is exams[examId]:
                    exams[examId]['active'] = '0'

def _generate_batch(folder, questions):
    with TemporaryDirectory(dir=folder) as tmp:
        work = Path(tmp)
        pages = render_questions(work, questions, work / "questions.pdf", batch=True)
        if not pages:
            return {}
        problems = {i: exam_problem(questions[k]) for i, k in pages.items()}
        (work / "problems.txt").write_text(str(problems), encoding="utf-8")
        for kind in (2, 3, 4):
            concat_vertical_cv(tmp, kind, 100, list(pages), False)
        reply = LLMManager().generateAnswer(tmp)
        results = {}
        for page, key in pages.items():
            values = reply["best_answer"].get(page, [])
            if values and normalize_page_answer(values, problems[page]) == values:
                votes = [[f"[{r['score']}, {r['usedTime']}] {r['name']}", r["answer_dict"][page]]
                         for r in reply.get("result", []) if page in r["answer_dict"]]
                results[key] = {"best": values, "votes": votes}
        return results

def complete_answer(result):
    return bool(result and all(result["best"]))

def valid_question(question, key):
    try:
        return isinstance(question, dict) and question_key(question) == key
    except (KeyError, TypeError, ValueError, AttributeError):
        return False

def cached_answers(folder, questions):
    cached = read_json(folder / "model_results.json")
    answers = {}
    for key, q in questions.items():
        result = cached.get(key)
        if not isinstance(result, dict): continue
        values = result.get("best")
        problem = exam_problem(q)
        if not values or normalize_page_answer(values, problem) != values: continue
        # 老版本只缓存完整答案。新缓存同时验证首次选项顺序。
        if "options" in result:
            if result["options"] != exam_digest(q["Options"]): continue
        elif not complete_answer(result):
            continue
        votes = result.get("votes")
        if not isinstance(votes, list):
            votes = []
        votes = [v for v in votes if isinstance(v, list) and len(v) == 2
                 and isinstance(v[0], str) and v[1] and normalize_page_answer(v[1], problem) == v[1]]
        answers[key] = {"best": values, "votes": votes}
    return answers

async def _run_batch(folder, questions, notify):
    try:
        answers = await asyncio.to_thread(_generate_batch, folder, questions)
        if answers:
            previous = cached_answers(folder, questions)
            registered = read_json(folder / "questions.json")
            path = folder / "model_results.json"
            cached = read_json(path)
            for key, result in answers.items():
                q = questions[key]
                if q != registered.get(key): continue
                result["options"] = exam_digest(q["Options"])
                if key in previous and questions[key]["ProblemType"] == 4:
                    result["best"] = [a or b for a, b in zip(previous[key]["best"], result["best"])]
                cached[key] = result
            write_json(path, cached)
    except Exception as exc:
        await asyncio.to_thread(notify, f"试卷 {folder.parent.name} 模型处理失败: {exc}")
    finally:
        now = time.monotonic()
        for key in questions:
            _exam_tasks.pop((folder, key), None)
            _exam_retry_after[folder, key] = now + 60

async def exam_answers(folder, questions, notify=print, *, wait=True):
    answers = cached_answers(folder, questions)
    if not any(model.get("enabled") for model in llm_models):
        if wait and any(not complete_answer(answers.get(k)) for k in questions):
            await asyncio.to_thread(notify, f"试卷 {folder.parent.name} 缺少答案，未启用模型")
        return answers
    now = time.monotonic()
    for pending_key, deadline in list(_exam_retry_after.items()):
        if deadline <= now:
            del _exam_retry_after[pending_key]
    pending, tasks = {}, set()
    for key, q in questions.items():
        if complete_answer(answers.get(key)): continue
        task = _exam_tasks.get((folder, key))
        if task:
            tasks.add(task)
        elif (folder, key) not in _exam_retry_after:
            pending[key] = q
    if pending:
        task = asyncio.create_task(_run_batch(folder, pending, notify))
        for key in pending:
            _exam_tasks[folder, key] = task
        tasks.add(task)
    if wait and tasks:
        await asyncio.gather(*(asyncio.shield(t) for t in tasks))
        return cached_answers(folder, questions)
    return answers

async def _handle_ykt_one(ykt):
    ykt.poll_authenticated = False
    await ykt.get_cookie()
    ykt.poll_authenticated = True
    await asyncio.to_thread(ykt.join_classroom)
    got, to_close_ids = await asyncio.to_thread(ykt.get_lesson)
    if got:
        await asyncio.to_thread(ykt.checkin_lesson)

    for lessonId in to_close_ids:
        ws = ykt.lessonIdDict.get(lessonId, {}).get('websocket')
        if ws is not None:
            try:
                await ws.close()
            except Exception as e:
                print(f"关闭 websocket 失败: {e}")
        ykt.lessonIdDict.pop(lessonId, None)

    asyncio.create_task(ykt.attend_lesson())

    ykt.courseList = await asyncio.to_thread(ykt.get_course_list)
    if ykt.lessonConfig["autoReadAnnouncements"] and ykt.courseList and ykt.announcementTask is None:
        ykt.announcementTask = asyncio.create_task(ykt.poll_announcements())
    ready = await ykt.get_exam(ykt.courseList)
    asyncio.create_task(ykt.attend_exam())
    return [(i, ykt.examIdDict[i]) for i in ready]

async def _poll_account(user):
    try:
        return await _handle_ykt_one(user)
    except Exception as exc:
        await asyncio.to_thread(user.msgmgr.sendMsg, f"检查失败: {exc}")
        return None

async def _handle_ykt_round(ykts, sync_tasks=None):
    if not ykts: return
    if sync_tasks is None:
        sync_tasks = {}
    first_poll = {u for u in ykts if not u.poll_started}
    carried = {u for u in ykts if u.poll_task is not None}
    for user in ykts:
        if user.poll_task is None:
            user.poll_started = True
            user.poll_task = asyncio.create_task(_poll_account(user))
    # 慢账号跨轮续用同一任务，避免重复扫码或反复启动同一次检查。
    await asyncio.wait([u.poll_task for u in ykts], timeout=1)
    groups = {}
    checked = set()
    for user in ykts:
        task = user.poll_task
        if not task.done(): continue
        user.poll_task = asyncio.create_task(_poll_account(user)) if user in carried else None
        entries = task.result()
        if entries is None: continue
        checked.add(user)
        for key, exam in entries:
            groups.setdefault(exam["scope"], []).append((user, key, exam))

    masters = sorted((u for u in ykts if u.examConfig["isMaster"]), key=lambda u: u.idx)
    for scope, task in list(sync_tasks.items()):
        if task.done():
            del sync_tasks[scope]
            task.result()
    for scope, group in groups.items():
        if scope not in sync_tasks:
            sync_tasks[scope] = asyncio.create_task(_sync_exam_group(group, masters, checked, first_poll))
    if sync_tasks:
        await asyncio.wait(sync_tasks.values(), timeout=1)

async def _sync_exam_group(group, masters, checked, first_poll):
    first, examId, exam = group[0]
    classroomId = str(exam["classroom_id"])
    names = {entry.get("classroom_name") for _, _, entry in group}
    ready = {user: entry for user, _, entry in group}
    sources = []
    if any(u.examConfig["isSlave"] and u.examConfig["an"] for u in ready):
        for master in masters:
            if master.domain != first.domain: continue
            if master in ready:
                sources.append((master, ready[master]))
                continue
            previous = master.examIdDict.get(examId)
            same_exam = previous is not None and str(previous['classroom_id']) == classroomId
            pending = (str(examId), classroomId) in master.pending_exams
            failed = classroomId in master.failed_classes
            discovering = master not in checked and master.poll_task is not None
            can_query = master.poll_authenticated and not failed and (pending or discovering)
            if same_exam and previous['active'] == '1' and "problems" in previous and can_query:
                sources.append((master, previous))
                continue
            first_check = master in first_poll and master not in checked and names.intersection(master.examConfig["classroomWhiteList"])
            if pending or failed or classroomId in master.checking_classes or (same_exam and (master not in checked or not master.courseList)) or first_check:
                sources.append((master, None))

    async def read_master(user, entry):
        if entry is None or user.examIdDict.get(examId) is not entry: return None
        try:
            return await user.get_master_answers(examId)
        except Exception as exc:
            await asyncio.to_thread(user.msgmgr.sendMsg, f"试卷 {examId} 查询主控作答失败: {exc}")
            return None

    answers = await asyncio.gather(*(read_master(u, entry) for u, entry in sources))
    answers = [value if u.examIdDict.get(examId) is entry else None
               for (u, entry), value in zip(sources, answers)]
    # 低优先级答案只补已确认未答的空缺。缺少主控状态时保留其后的作答。
    blocked = None in answers
    if blocked:
        answers = answers[:answers.index(None)]

    async def sync(user, key, entry):
        if user.examIdDict.get(key) is not entry: return
        values = [None if master is user else answer for (master, _), answer in zip(sources, answers)]
        try:
            await user.sync_exam(key, values, blocked)
        except Exception as exc:
            await asyncio.to_thread(user.msgmgr.sendMsg, f"试卷 {key} 同步失败: {exc}")

    await asyncio.gather(*(sync(user, key, entry) for user, key, entry in group))

async def ykt_users():
    ykts = [yuketang(user, idx) for idx, user in enumerate(users) if user.get('enabled', False)]
    sync_tasks = {}
    while True:
        await _handle_ykt_round(ykts, sync_tasks)
        await asyncio.sleep(30)
