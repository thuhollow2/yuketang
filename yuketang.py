import asyncio
import websockets
import json
import requests
import os
import time
import re
import ast
import uuid
import math
import shutil
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from html import escape
from datetime import datetime
from urllib.parse import urlparse
from weakref import WeakValueDictionary
from random import randint
from send import SendManager
from llm import LLMManager, models as llm_models, model_pdf_path, normalize_page_answer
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

def _online_rate_limited(exc):
    return isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 429

def _online_read_pages(readPages, total):
    if readPages is not None and not readPages.issubset(range(total)):
        raise ValueError("阅读页码超出课件范围")
    return readPages

def _online_status(details, readPages, confirmed, answered, results):
    _, _, _, total, pages, media, problems, slides = details
    if readPages is None:
        status = "服务端已标记完成"
    else:
        for i in media.keys() - readPages:
            results.setdefault(i, "媒体页未确认")
        for i in pages - readPages:
            results[i] = "普通页未确认"
        status = (f"已读 {len(readPages)}/{total} 页，普通页 {len(pages & readPages)}/{len(pages)}，"
                  f"媒体页 {len(confirmed & readPages)}/{len(media)}")
        waiting = answered - readPages
        if waiting:
            status = (f"已处理 {len(readPages | answered)}/{total} 页（{len(waiting)} 页已作答待同步），"
                      f"服务端{status}")
    if slides:
        status += f"，问题页已作答 {len(answered)}/{len(problems)}"
    elif problems:
        status += f"，问题页跳过 {len(problems)}"
    return status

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

_model_tasks = {}
_model_retry_after = {}

async def _sleep_until_next(nextCheck, interval):
    now = time.monotonic()
    while nextCheck <= now:
        nextCheck += interval
    await asyncio.sleep(nextCheck - now)
    return nextCheck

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
        self.courseListFailed = False
        self.lessonTasks = {}
        self.poll_task = None
        self.poll_started = False
        self.poll_authenticated = False
        self.checking_classes = set()
        self.failed_classes = set()
        self.pending_exams = set()
        self.onlineLearningExecutor = ThreadPoolExecutor(max_workers=1)
        self.onlineLearningRetryUntil = 0.0
        self.cardsHistory = {}
        self.name = yt_config['name']
        self.domain = yt_config['domain']
        self.services = yt_config.get('services', [])
        self.lessonConfig = {
            "classroomWhiteList": [],
            "classroomBlackList": [],
            "classroomStartTimeDict": {},
            "autoLocationCheckin": False,
            "autoReadAnnouncements": False,
            "autoOnlineLearning": False,
            "useAI": False,
            "autoSubmitAnswers": False,
            "sendSlides": False,
            "notifySlideChanges": False,
            **yt_config.get("lesson", {}),
        }
        self.examConfig = {
            "classroomWhiteList": [],
            "useAI": False,
            "autoSubmitAnswers": False,
            "sendPaper": False,
            "isMaster": False,
            "isSlave": False,
            "x_access_token": "",
            **yt_config.get("exam", {}),
        }
        self.otherConfig = {
            "classroomCodeList": [],
            **yt_config.get("other", {}),
        }
        self.msgmgr = SendManager(f"[{self.name}]\n", self.services)
        self.ua = "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36"

    def reset_lesson_state(self):
        self.courseList = []
        self.courseListFailed = False
        self.cardsHistory.clear()
        task = self.lessonTasks.pop("autoOnlineLearning", None)
        if task:
            task.cancel()

    async def get_cookie(self):
        flag = 0
        qr_filename = os.path.join(qr_dir, f"qrcode_{sanitize_filename(self.name)}.jpg")
        cookie_filename = os.path.join(cookie_dir, f"cookie_{sanitize_filename(self.name)}.txt")
        def read_cookie():
            with open(cookie_filename, "r", encoding="utf-8") as f:
                lines = f.readlines()
            cookie = lines[0].strip()
            if self.cookie != cookie:
                self.reset_lesson_state()
            self.cookie = cookie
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
        self.reset_lesson_state()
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
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        return response.json()['data']['list']

    def get_lesson_courses(self, courseList):
        whitelist = self.lessonConfig["classroomWhiteList"]
        blacklist = self.lessonConfig["classroomBlackList"]
        return [course for course in courseList
                if course.get("name") and (not whitelist or course["name"] in whitelist)
                and course["name"] not in blacklist]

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
        for course in self.get_lesson_courses(courseList):
            name = course.get("name")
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

            nextCheck = await _sleep_until_next(nextCheck, 10 * 60)

    async def _online_call(self, func, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.onlineLearningExecutor, partial(func, *args))

    def _pause_online_learning(self, response):
        retry = response.headers.get("Retry-After", "")
        delay = max(600, int(retry)) if retry.isdecimal() else 600
        self.onlineLearningRetryUntil = time.monotonic() + delay

    def get_online_data(self, path, **params):
        response = requests.get(
            f"https://{self.domain}/v2/api/web/{path}", params=params,
            headers={"User-Agent": self.ua, "cookie": self.cookie}, timeout=timeout,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("errcode", 0) != 0 or not result.get("data"):
            raise ValueError(result.get("errmsg") or "未返回课件数据")
        return result["data"]

    def get_online_activities(self, classroomId):
        cookie = self.cookie
        seen = set()
        page = 0
        while self.cookie == cookie:
            data = self.get_online_data(f"logs/learn/{classroomId}", actype=-1, page=page, offset=100, sort=-1)
            previous = len(seen)
            for row in data["activities"]:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("id") or (row.get("type"), row.get("courseware_id"), row.get("title")))
                if key in seen:
                    continue
                seen.add(key)
                # TODO: 批量发布、图文、视频、讨论、作业、音频（15、16、17、18、19、30）。
                if row.get("type") == 2 and row.get("courseware_id"):
                    yield row
            if not data["has_more"]:
                return
            if len(seen) == previous:
                raise RuntimeError("线上学习分页没有前进")
            page += 1

    def get_read_pages(self, classroomId, cardsId):
        depth = self.get_online_data("cards/view_depth", classroom_id=classroomId, cards_id=cardsId)
        if depth.get("finish_time") and depth["finish_time"] != "0":
            return
        detail = depth.get("depth_detail")
        if not isinstance(detail, list) or any(not str(i).isdecimal() for i in detail):
            raise ValueError("未返回有效阅读进度")
        readPages = set(map(int, detail))
        if int(depth.get("depth", len(readPages))) != len(readPages):
            raise ValueError("阅读进度与明细不一致")
        return readPages

    def get_cards_slides(self, classroomId, cardsId):
        cards = self.get_online_data(f"cards/detlist/{cardsId}", classroom_id=classroomId)
        slides = cards["Slides"]
        if not slides:
            raise ValueError("课件页数为空")
        indexed = {int(s.get("PageIndex", i)) - 1: s for i, s in enumerate(slides, 1)}
        if indexed.keys() != set(range(len(slides))):
            raise ValueError("课件页码异常")
        # 汇总只包含问题页，不能直接按数组下标与课件对齐。
        for record in cards.get("problem_results") or []:
            page = (record.get("slide") or {}).get("PageIndex")
            if not page: continue
            slide = indexed.get(int(page) - 1)
            if slide and str((slide.get("Problem") or {}).get("ProblemID")) == str(record.get("id")):
                slide["cards_result"] = record
        return [indexed[i] for i in range(len(slides))]

    def get_unread_pages(self, classroomId, cardsId):
        cookie = self.cookie
        readPages = self.get_read_pages(classroomId, cardsId)
        if readPages is None or self.cookie != cookie:
            return
        slides = self.get_cards_slides(classroomId, cardsId)
        _online_read_pages(readPages, len(slides))
        if len(readPages) == len(slides):
            return
        pages, media, problems = set(), {}, set()
        for i, slide in enumerate(slides):
            if i in readPages:
                continue
            slideType = get_slide_type(slide)
            if slideType == "problem":
                problems.add(i)
            elif slideType == "media":
                media[i] = slide
            else:
                pages.add(i)
        modelSlides = []
        if problems and self.lessonConfig["useAI"]:
            modelSlides = [cards_slide(i, s) for i, s in enumerate(slides, 1)]
        return len(slides), pages, media, problems, modelSlides

    def get_unfinished_cards(self, courseList):
        cookie = self.cookie
        activities = {}
        errors = []
        for course in self.get_lesson_courses(courseList):
            if self.cookie != cookie: break
            name = course.get("name")
            try:
                classroomId = course["classroom_id"]
                for row in self.get_online_activities(classroomId):
                    cardsId = str(row["courseware_id"])
                    title = row.get("title") or cardsId
                    try:
                        deadline = int(row.get("end") or 0)
                    except (TypeError, ValueError, OverflowError):
                        errors.append(f"{name}《{title}》截止时间无效，跳过")
                        continue
                    if 0 < deadline <= time.time() * 1000:
                        continue
                    activities[classroomId, cardsId] = course, title, deadline
            except Exception as exc:
                if _online_rate_limited(exc):
                    self._pause_online_learning(exc.response)
                    errors.append(f"{name} 列表扫描遇到 HTTP 429，本轮停止，已找到 {len(activities)} 份课件，待处理总数未知")
                    return None, errors
                errors.append(f"{name} 线上学习列表检查失败: {exc}")

        pending = {}
        for index, (key, (course, title, deadline)) in enumerate(activities.items()):
            if self.cookie != cookie: break
            try:
                result = self.get_unread_pages(*key)
                if result is not None:
                    pending[key] = (course, title, deadline, *result)
            except Exception as exc:
                if _online_rate_limited(exc):
                    self._pause_online_learning(exc.response)
                    errors.append(f"{course['name']}《{title}》扫描遇到 HTTP 429，本轮停止，"
                                  f"已确认待处理 {len(pending)} 份，尚有 {len(activities) - index} 份未检查完")
                    return None, errors
                errors.append(f"{course['name']}《{title}》课件检查失败: {exc}")
        return pending, errors

    async def submit_online_learning(self, classroomId, cardsId, pageCount, pages, userId, active):
        """普通页提交阅读记录。pages 为空时只同步作答后的课件进度。"""
        cookie = "; ".join(item.strip() for item in self.cookie.split(";") if item.strip())
        cookie += f"; classroomId={classroomId}"
        data = [0.0] * pageCount
        for page in pages:
            data[page] = 5.0
        async with websockets.connect(
            f"wss://{self.domain}/ws/",
            origin=f"https://{self.domain}",
            additional_headers={"Cookie": cookie, "User-Agent": self.ua},
            ping_timeout=100,
            ping_interval=5,
        ) as websocket:
            authorized = await asyncio.wait_for(recv_json(websocket), timeout=15)
            if not active(): return
            if authorized.get("op") != "authorize" or authorized.get("result") != "passed":
                raise RuntimeError("课件学习 WebSocket 授权失败")
            await websocket.send(json.dumps({
                "op": "view_record",
                "cardsID": int(cardsId),
                "start_time": int(time.time()),
                "data": data,
                "user_id": userId,
                "platform": "web",
                "type": "cache",
            }))
            result = await asyncio.wait_for(recv_json(websocket), timeout=15)
            if not active(): return
            if result.get("errno") != 0:
                raise RuntimeError(result.get("errmsg", "课件阅读进度提交失败"))
            page = {"op": "view_record", "cardsID": int(cardsId), "platform": "web", "type": "page"}
            if pages:
                page["auto_page"] = True
            await websocket.send(json.dumps(page))
            result = await asyncio.wait_for(recv_json(websocket), timeout=15)
            if result.get("errno"):
                raise RuntimeError(result.get("errmsg") or "课件阅读进度保存失败")
            if (result.get("ret") or {}).get("saveerror"):
                raise RuntimeError("课件阅读进度保存失败")

    def get_media_progress(self, cardsId, slide, media, courseId, userId, classroomId):
        key = f"{slide['SlideIndex']}:{get_media_id(media['URL'])}"
        response = requests.get(
            f"https://{self.domain}/video-log/get_video_watch_progress/",
            params={"user_id": userId, "cid": courseId, "classroom_id": classroomId,
                    "cards_id": cardsId, "slide": slide["SlideIndex"],
                    "video_type": "ykt_cards", "vtype": "rate", "v_url": media["URL"]},
            headers={"User-Agent": self.ua, "cookie": self.cookie,
                     "classroom-id": str(classroomId), "xtbz": "ykt"},
            timeout=timeout, allow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("code") != 0:
            raise ValueError(result.get("errmsg") or "媒体进度查询失败")
        return (result.get("data") or {}).get(key)

    def build_media_heartbeat(self, cardsId, slide, media, courseId, userId,
                              classroomId, point, event, duration, pageId, sequence):
        return {
            "i": 5, "et": event, "p": "web", "n": urlparse(media["source"]).hostname or "",
            "lob": "ykt", "cp": round(point, 1), "fp": 0, "tp": round(point, 1),
            "sp": 1, "ts": str(int(time.time() * 1000)), "u": userId, "uip": "",
            "c": courseId, "v": cardsId, "skuid": "", "classroomid": classroomId,
            "cc": "", "d": round(duration, 1), "pg": pageId, "sq": sequence,
            "t": "ykt_cards", "cards_id": cardsId, "slide": slide["SlideIndex"],
            "v_url": media["URL"],
        }

    def online_headers(self, classroomId):
        headers = {"User-Agent": self.ua, "cookie": self.cookie,
                   "classroom-id": str(classroomId), "xtbz": "ykt"}
        csrf = next((part.strip().partition("=")[2] for part in self.cookie.split(";")
                     if part.strip().startswith("csrftoken=")), "")
        if csrf:
            headers["X-CSRFToken"] = csrf
        return headers

    def send_media_heartbeats(self, classroomId, heartData):
        response = requests.post(
            f"https://{self.domain}/video-log/heartbeat/", headers=self.online_headers(classroomId),
            json={"heart_data": heartData}, timeout=timeout,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("success") is False:
            raise ValueError(result.get("errmsg") or "媒体心跳提交失败")

    async def submit_media_learning(self, classroomId, cardsId, slide, media,
                                    courseId, userId, active):
        record = await self._online_call(
            self.get_media_progress, cardsId, slide, media, courseId, userId, classroomId
        )
        if not active() or (record and record.get("completed")):
            return record
        duration = await self._online_call(get_media_duration, media["source"], (record or {}).get("video_length"))
        step = max(0.1, min(5, math.floor(duration * 0.05 * 10) / 10))
        for start in (0.0, 1.0):
            if not active() or start >= duration:
                break
            point = start
            pageId = f"{cardsId}_{uuid.uuid4().hex}"
            sequence = 0
            heartData = [self.build_media_heartbeat(
                cardsId, slide, media, courseId, userId,
                classroomId, point, "play", duration, pageId, sequence
            )]
            while point < duration:
                await asyncio.sleep(5.0)
                if not active(): return
                for _ in range(10):
                    sequence += 1
                    point = min(point + step, duration)
                    event = "videoend" if point >= duration else "heartbeat"
                    heartData.append(self.build_media_heartbeat(
                        cardsId, slide, media, courseId, userId,
                        classroomId, point, event, duration, pageId, sequence
                    ))
                    if point >= duration:
                        break
                await self._online_call(self.send_media_heartbeats, classroomId, heartData)
                if not active(): return
                heartData.clear()
            record = await self._online_call(
                self.get_media_progress, cardsId, slide, media, courseId, userId, classroomId
            )
            if record and record.get("completed"):
                break
        return record

    def submit_cards_answer(self, classroomId, cardsId, i, answer, version, active):
        # 每题重新核对，避免前一题提交期间用户已完成后面的题目。
        readPages = self.get_read_pages(classroomId, cardsId)
        if not active(): return
        if readPages is None or i in readPages:
            return "已读"
        slides = self.get_cards_slides(classroomId, cardsId)
        _online_read_pages(readPages, len(slides))
        current = [cards_slide(n, s) for n, s in enumerate(slides, 1)]
        if cards_version(current) != version:
            return "课件内容已变化，下轮重新检查"
        slide = current[i]
        if slide["answered"]:
            return "已有作答"
        if not active(): return
        base = f"https://{self.domain}"
        headers = self.online_headers(classroomId)
        tp = slide["problem"]["problemType"]
        data = {"classroom_id": classroomId, "cards_problem_id": slide["id"], "duration": 0}
        if tp == 5:
            response = requests.get(
                base + "/v/cards/subjective_problem_result_student", headers=headers, timeout=timeout,
                params={"cards_id": cardsId, "problem_id": slide["id"]},
            )
            response.raise_for_status()
            result = response.json()
            if not result.get("success"):
                raise ValueError(result.get("msg") or "主观题状态查询失败")
            state = result.get("data")
            if not isinstance(state, dict):
                raise ValueError("主观题状态查询未返回有效数据")
            if state.get("problem_result_id") or cards_subject_answer(state.get("subj_result")):
                return "已有主观题作答"
            # 个人题可能省略 is_group_problem，仍需避开小组和临时组。
            if state.get("is_temporary") or state.get("is_group_problem", state.get("team_info")):
                return "小组主观题"
            path = "/v/cards/new_answer_subj_problem/"
            content = "<p>" + escape(answer[0]).replace("\n", "<br/>") + "</p>"
            data.update(cards_id=cardsId, group_id=0, team_id=0, ans_type="web",
                        text_num=len(answer[0]), pic_num=0, voice_num=0,
                        answer_content={"title": "", "content": content, "pics": [], "audios": [],
                                        "attachments": {"filelist": []}})
        else:
            path = "/v2/api/web/cards/problem_result"
            data["result"] = {str(i): v for i, v in enumerate(answer, 1)} if tp == 4 else "".join(answer)
        if not active(): return
        response = requests.post(base + path, headers=headers, json=data, timeout=timeout)
        response.raise_for_status()
        result = response.json()
        success = result.get("success") if tp == 5 else result.get("errcode") == 0
        if not success:
            raise ValueError(result.get("errmsg") or result.get("msg") or "提交失败")
        return "已提交"

    async def answer_cards(self, classroomId, cardsId, slides, unread, active, results, submitted):
        _, problems = lesson_problems(slides)
        questions = {key: q for key, q in lesson_questions(problems).items()
                     if q["page"] - 1 in unread and not slides[q["page"] - 1]["answered"]}
        for i in unread - {q["page"] - 1 for q in questions.values()}:
            results[i] = "已有作答" if slides[i].get("answered") else "题型暂不支持或题目信息不完整"
        if not questions or not active(): return

        version = cards_version(slides)
        folder = Path(file_dir, self.domain, "cards", str(classroomId), str(cardsId), version)
        folder.mkdir(parents=True, exist_ok=True)
        # 答案缓存按整份课件分版，提交记录只跟随当前题目。
        history = self.cardsHistory.setdefault((self.domain, classroomId, cardsId), {})

        async def apply(answers):
            for key, q in list(questions.items()):
                if not active(): return
                i = q["page"] - 1
                pageKey = cards_version([slides[i]])
                if history.get(pageKey) == "已提交":
                    slides[i]["answered"] = True
                    results[i] = "此前已提交"
                    del questions[key]
                    continue
                if not complete_answer(answers.get(key)): continue
                del questions[key]
                answer = answers[key]["best"]
                status = ""
                if self.lessonConfig["autoSubmitAnswers"]:
                    try:
                        status = await self._online_call(self.submit_cards_answer, classroomId, cardsId,
                                                         i, answer, version, active)
                    except (requests.RequestException, ValueError) as exc:
                        if _online_rate_limited(exc): raise
                        results[i] = f"提交失败（{exc}）"
                        continue
                    if status is None: return
                if status == "已提交":
                    submitted.add(i)
                    history[pageKey] = status
                    results[i] = f"{status} {answer}"
                elif status in ("", "小组主观题"):
                    if history.get(pageKey) != answer:
                        results[i] = f"{status}参考答案 {answer}"
                        history[pageKey] = answer
                    elif status:
                        results[i] = f"{status}，未自动提交"
                else:
                    if status in ("已有作答", "已有主观题作答"):
                        slides[i]["answered"] = True
                    results[i] = status

        # 已有完整答案立即处理，缺答页再共用课堂 PPT 的模型任务。
        await apply(cached_answers(folder, questions, lesson=True))
        if not questions or not active(): return
        enabled = [m["type"] for m in llm_models if m.get("enabled")]
        if not enabled:
            for q in questions.values():
                results[q["page"] - 1] = "缺少答案，未启用模型"
            return

        materials = False
        if any(s["cover"] or s.get("has_images") for s in slides) or any(tp != "compatible" for tp in enabled):
            async with _get_fetch_lock(folder, 2):
                if not active(): return
                try:
                    await self._online_call(prepare_lesson_files, folder, slides, problems, None, active)
                    materials = (folder / "long.jpg").is_file()
                except (OSError, ValueError) as exc:
                    if _online_rate_limited(exc): raise
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"课件 {cardsId} 图片处理失败，继续使用已有资料: {exc}")
        if not active(): return
        for key, q in list(questions.items()):
            page = q["page"]
            slide = slides[page - 1]
            text = not slide["has_images"] and q["body"] and all(q["option_values"])
            if not text and not (materials and (folder / f"raw_{page}.jpg").is_file()):
                results[page - 1] = "题面或选项缺失，等待下轮检查"
                del questions[key]
        if not questions: return
        answers = await model_answers(folder, questions, self.msgmgr.sendMsg, lesson=True, title=f"课件 {cardsId}")
        if not active(): return
        await apply(answers)
        for q in questions.values():
            results[q["page"] - 1] = "模型缺答或答案不完整"

    async def check_online_learning(self, courseList):
        cookie = self.cookie
        started = time.monotonic()
        pending, report = await self._online_call(self.get_unfinished_cards, courseList)
        if self.cookie != cookie:
            report.append("登录状态变化，本轮停止")
            pending = None
        if pending is not None:
            scanTime = time.monotonic() - started
            await asyncio.to_thread(self.msgmgr.sendMsg, f"线上学习扫描耗时 {scanTime:.1f} 秒，未截止且未完成 {len(pending)} 份课件")
        if not pending:
            await asyncio.to_thread(self.msgmgr.sendMsg, "线上学习结果\n" + ("\n".join(report) or "没有待处理课件"))
            return

        userId = None
        for index, ((classroomId, cardsId), details) in enumerate(pending.items(), 1):
            course, title, deadline, total, pages, media, problems, slides = details
            name = f"{course['name']}《{title}》"
            if self.cookie != cookie:
                report.append(f"登录状态变化，本轮停止，尚有 {len(pending) - index + 1} 份课件未处理")
                break
            if 0 < deadline <= time.time() * 1000:
                report.append(f"{name}：处理前已截止，跳过")
                continue

            await asyncio.to_thread(self.msgmgr.sendMsg, f"线上学习 {index}/{len(pending)}：{name}")
            results, notes, confirmed, submitted = {}, [], set(), set()
            limited = False

            def active():
                return not limited and self.cookie == cookie and not (0 < deadline <= time.time() * 1000)

            @contextmanager
            def stage(label):
                nonlocal limited
                try:
                    yield
                except Exception as exc:
                    if _online_rate_limited(exc):
                        limited = True
                        self._pause_online_learning(exc.response)
                        notes.append(f"{label}遇到 HTTP 429，停止本轮线上学习，稍后再查")
                    else:
                        notes.append(f"{label}失败：{str(exc) or type(exc).__name__}")

            syncProblems = bool(slides) and self.lessonConfig["autoSubmitAnswers"]
            if userId is None and (pages or media or syncProblems) and active():
                with stage("用户信息查询"):
                    info = await self._online_call(self.get_online_data, "userinfo")
                    userId = int(info[0]["user_id"])
            if pages and userId is not None and active():
                with stage("普通页"):
                    await self.submit_online_learning(classroomId, cardsId, total, pages, userId, active)
            if media and userId is not None and active():
                with stage("媒体页"):
                    await self.check_cards_media(classroomId, cardsId, course, userId, media, active, results, confirmed)
            if slides and active():
                with stage("问题页"):
                    await self.answer_cards(classroomId, cardsId, slides, problems, active, results, submitted)

            if active():
                answered = submitted.copy()
                if slides:
                    answered.update(i for i in problems if slides[i].get("answered"))
                with stage("进度回查"):
                    readPages = await self.check_cards_progress(classroomId, cardsId, total)
                    if syncProblems and readPages is not None and answered - readPages and active():
                        # 已作答的题目只同步进度，不重交答案。
                        if userId is not None:
                            with stage("问题页进度同步"):
                                await self.submit_online_learning(classroomId, cardsId, total, (), userId, active)
                        if submitted and active():
                            await asyncio.sleep(1)
                        if active():
                            with stage("进度复查"):
                                readPages = await self.check_cards_progress(classroomId, cardsId, total)
                    notes.insert(0, _online_status(details, readPages, confirmed, answered, results))

            if self.cookie != cookie:
                notes.append("登录状态变化，本轮停止")
            elif 0 < deadline <= time.time() * 1000:
                notes.append("处理途中已截止，后续页面跳过")
            if results:
                notes.append("，".join(f"第 {i + 1} 页{results[i]}" for i in sorted(results)))
            report.append(f"{name}：" + "；".join(notes))
            if limited or self.cookie != cookie:
                report.append(f"本轮尚有 {len(pending) - index} 份课件未处理")
                break

        await asyncio.to_thread(self.msgmgr.sendMsg, "线上学习结果\n" + "\n".join(report))

    async def check_cards_progress(self, classroomId, cardsId, total):
        readPages = await self._online_call(self.get_read_pages, classroomId, cardsId)
        return _online_read_pages(readPages, total)

    async def check_cards_media(self, classroomId, cardsId, course, userId, media, active, results, confirmed):
        for i, slide in media.items():
            mediaItems = get_slide_media(slide)
            if not mediaItems:
                results[i] = "无可处理的媒体，跳过"
                continue
            reasons = []
            if len({get_media_id(item["URL"]) for item in mediaItems}) < len(mediaItems):
                reasons.append("不同媒体共用进度标识，无法逐项确认")
            for n, item in enumerate(mediaItems, 1):
                if not active(): return
                try:
                    source = get_media_source(item)
                    if not source:
                        reasons.append(f"第 {n} 项缺少播放地址")
                        continue
                    record = await self.submit_media_learning(
                        classroomId, cardsId, slide, dict(item, source=source), course["course"]["id"], userId, active
                    )
                    if not active(): return
                    if not record:
                        reasons.append(f"第 {n} 项未查到媒体记录")
                    elif not record.get("completed"):
                        reasons.append(f"第 {n} 项媒体未完成")
                except Exception as exc:
                    if _online_rate_limited(exc): raise
                    error = type(exc).__name__
                    if isinstance(exc, requests.HTTPError) and exc.response is not None:
                        error = f"HTTP {exc.response.status_code}"
                    elif type(exc) is ValueError and not re.search(r"://|[?&=]", str(exc)):
                        error = str(exc) or error
                    reasons.append(f"第 {n} 项处理失败（{error}）")
                finally:
                    if reasons:
                        results[i] = "、".join(reasons)
            if not reasons:
                confirmed.add(i)

    async def poll_online_learning(self):
        nextCheck = time.monotonic()
        while True:
            try:
                if time.monotonic() >= self.onlineLearningRetryUntil:
                    await self.check_online_learning(self.courseList)
            except Exception as exc:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"线上学习检查失败: {exc}")
            nextCheck = await _sleep_until_next(nextCheck, 10 * 60)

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
            cached = await model_answers(exam["scope"], missing, self.msgmgr.sendMsg, wait=False)
            if self.examIdDict.get(examId) is not exam: return
            if cached:
                await self.update_exam_answers(examId, cached, cached.keys())
                for key, result in cached.items():
                    if complete_answer(result):
                        missing.pop(key, None)

        if not self.examConfig["autoSubmitAnswers"] or self.examIdDict.get(examId) is not exam: return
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
            if self.examConfig["sendPaper"]:
                try:
                    await asyncio.to_thread(self.msgmgr.sendFile, str(pdf))
                except Exception as exc:
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"试卷 {examId} 推送失败: {exc}")

            if self.examIdDict.get(examId) is not exam: return
            if self.examConfig["useAI"] and required:
                answers = await model_answers(folder, required, self.msgmgr.sendMsg)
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
            if self.examConfig["autoSubmitAnswers"]:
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
        if not self.examConfig["autoSubmitAnswers"] or not exam or not exam.get("problems"): return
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
        lesson = self.lessonIdDict[lessonId]
        stop = lesson['stop'] = Event()
        base = Path(file_dir, self.domain, "lesson", str(ppt_id))
        async with _get_fetch_lock(base, 1):
            if stop.is_set() or lesson.get('presentation_status'): return
            info = read_json(base / "ppt.json")
            previous = (info.get('data') or {}).get('slides')
            if previous is None or lesson.get('refresh'):
                url = f"https://{self.domain}/api/v3/lesson/presentation/fetch?presentation_id={ppt_id}"
                headers = {
                    "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
                    "User-Agent": self.ua,
                    "cookie": self.cookie,
                    "Authorization": lesson['Authorization']
                }
                res = await asyncio.to_thread(requests.get, url, headers=headers, timeout=timeout)
                if stop.is_set(): return
                self.set_authorization(res, lessonId)
                fresh = res.json()
                slides = fresh['data']['slides']
                # 同编号更新时隔离旧图片和仍在生成的答案。
                if info.get('_revised') or (info and previous != slides):
                    fresh['_revised'] = True
                info = fresh
                write_json(base / "ppt.json", info)
                lesson.pop('refresh', None)

            slides = info['data']['slides']
            folder = base / exam_digest(slides)[:16] if info.get('_revised') else base
            folder.mkdir(exist_ok=True)
            items, problems = lesson_problems(slides)
            lesson['problems'] = items
            lesson['covers'] = [s['index'] for s in slides if s.get('cover')]
            lesson['presentation_status'] = True
        await self.lesson_answers(lessonId, lesson.copy(), folder, problems, slides)

    async def lesson_answers(self, lessonId, lesson, folder, problems, slides=None):
        items = {p['index']: p for p in lesson['problems'].values()}
        questions = lesson_questions(problems)
        import_lesson_reply(folder, questions)
        cached = cached_answers(folder, questions, lesson=True)

        def active():
            current = self.lessonIdDict.get(lessonId, {})
            return current.get('presentation') == lesson['presentation'] and current.get('problems') is lesson['problems']

        def update(answers, first):
            lines = ["LLM答案列表:" if first else "LLM补充答案:"]
            for key, q in list(questions.items()):
                page = q['page']
                result = answers.get(key)
                if complete_answer(result):
                    del questions[key]
                if not first and (not result or result['best'] == items[page].get('llm_answer')): continue
                title = EXAM_TYPE_NAMES.get(q['problemType'], '其它题型')
                lines.extend(["-" * 20, f"PPT: 第{page}页 {title} {fmt_num(q['score'])}分"])
                if not result:
                    lines.append("无答案")
                    continue
                items[page]['llm_answer'] = result['best']
                lines.append(f"最佳答案: {result['best']}")
                lines.extend(f"{label}: {values}" for label, values in result['votes'])
            if len(lines) > 1:
                return f"{lesson['header']}\n消息: " + "\n".join(lines)

        text = update(cached, True) if cached else None
        if slides is not None:
            self.schedule_unlocks(lessonId)
            (folder / "problems.txt").write_text(str(problems), encoding="utf-8")
            listing = format_json_to_text(lesson['problems'], lesson.get('unlockedproblem', []))
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n{listing}")
        if text:
            await asyncio.to_thread(self.msgmgr.sendMsg, text)

        async def generate():
            first = not cached
            while questions and active() and self.lessonConfig['useAI']:
                answers = await model_answers(folder, questions, self.msgmgr.sendMsg, lesson=True,
                                              title=f"课件 {lesson['presentation']}")
                if not active() or not any(m.get('enabled') for m in llm_models): return
                text = update(answers, first)
                if text:
                    await asyncio.to_thread(self.msgmgr.sendMsg, text)
                if not questions: return
                first = False
                await asyncio.sleep(30)

        if slides is None:
            return await generate()
        stop = lesson['stop']
        try:
            async with _get_fetch_lock(folder, 2):
                if stop.is_set(): return
                pdf = await asyncio.to_thread(prepare_lesson_files, folder, slides, problems, stop)
        except (OSError, ValueError) as exc:
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n课件图片处理失败，继续使用已有文件: {exc}")
            pdf = lesson_pdf(folder)
        if stop.is_set(): return
        if self.lessonConfig['sendSlides']:
            await asyncio.gather(generate(), asyncio.to_thread(self.send_presentation, lesson, pdf))
        else:
            await generate()

    def send_presentation(self, lesson, pdf):
        if not pdf.exists():
            self.msgmgr.sendMsg(f"{lesson['header']}\n消息: 没有PPT")
            return
        name = sanitize_filename(lesson['classroomName'].strip() + "-" + lesson['title'].strip())
        try:
            with TemporaryDirectory(dir=pdf.parent) as tmp:
                path = Path(tmp) / (name + ".pdf")
                shutil.copyfile(pdf, path)
                if not lesson['stop'].is_set():
                    self.msgmgr.sendFile(str(path))
        except Exception as exc:
            self.msgmgr.sendMsg(f"{lesson['header']}\nPPT推送失败: {exc}")

    def schedule_unlocks(self, lessonId):
        lesson = self.lessonIdDict[lessonId]
        task = lesson.get('unlock_task')
        if 'problems' in lesson and lesson.get('pending') and (not task or task.done()):
            lesson['unlock_task'] = asyncio.create_task(self.unlock_problems(lessonId, lesson))

    async def unlock_problems(self, lessonId, lesson):
        while lesson.get('pending'):
            pid = lesson['pending'].pop(0)
            problem = lesson['problems'].get(pid)
            if not problem:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n未找到解锁题目 {pid}")
                continue
            tp = problem['problemType']
            title = EXAM_TYPE_NAMES.get(tp, "其它题型")
            lines = [f"{lesson['header']}\n解锁问题:", f"PPT: 第{problem['index']}页 {title} {fmt_num(problem.get('score', 0))}分",
                     f"问题: {problem['body']}"]
            lines.extend(f"- {o['key']}: {o.get('value', '')}" for o in problem.get('options') or [])
            lines.append("答案: " + (", ".join(problem.get('llm_answer') or []) or "暂无"))
            await asyncio.to_thread(self.msgmgr.sendMsg, "\n".join(lines))
            if self.lessonConfig['autoSubmitAnswers']:
                await asyncio.sleep(randint(5, 10))
                await asyncio.to_thread(self.answer_lesson, lessonId, pid, problem)

    def answer_lesson(self, lessonId, pid, problem):
        lesson = self.lessonIdDict.get(lessonId)
        if not lesson: return

        def active():
            return self.lessonIdDict.get(lessonId) is lesson and lesson.get('problems', {}).get(pid) is problem

        if not active(): return
        tp = problem['problemType']
        title = EXAM_TYPE_NAMES.get(tp, "其它题型")
        header = f"{lesson['header']}\nPPT: 第{problem['index']}页 {title} {fmt_num(problem.get('score', 0))}分"
        answer = problem.get('llm_answer')
        if not answer:
            if tp in (1, 2, 3, 6):
                options = problem.get('options') or []
                answer = [options[0]['key']] if options else []
            elif tp == 4:
                answer = [''] * len(problem.get('blanks') or [])
            else:
                answer = ['']
        if not answer:
            self.msgmgr.sendMsg(f"{header}\n题目缺少选项或填空信息，已跳过")
            return

        url = f"https://{self.domain}/api/v3/lesson/problem/answer"
        headers = {
            "referer": f"https://{self.domain}/lesson/fullscreen/v3/{lessonId}?source=5",
            "User-Agent": self.ua,
            "cookie": self.cookie,
            "Content-Type": "application/json",
            "Authorization": lesson['Authorization']
        }
        data = {
            "dt": int(time.time() * 1000) - randint(1, 1000),
            "problemId": pid, "problemType": tp,
            "result": answer if tp != 5 else {"content": answer[0], "pics": [{"pic": "", "thumb": ""}]}
        }
        try:
            for attempt in range(3):
                if not active(): return
                res = requests.post(url=url, headers=headers, json=data, timeout=timeout)
                if not active(): return
                self.set_authorization(res, lessonId)
                if res.json().get('msg') == 'OK':
                    self.msgmgr.sendMsg(f"{header}\n问题: {problem['body']}\n提交答案: {answer}")
                    return
                if attempt < 2:
                    time.sleep(1)
            self.msgmgr.sendMsg(f"{header}\n提交答案失败")
        except (requests.RequestException, ValueError) as exc:
            self.msgmgr.sendMsg(f"{header}\n提交答案失败: {exc}")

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
        lesson = self.lessonIdDict[lessonId]
        try:
            await self.listen_lesson(lessonId, lesson)
        finally:
            if self.lessonIdDict.get(lessonId) is lesson:
                del self.lessonIdDict[lessonId]
            self.stop_lesson_answers(lesson)

    @staticmethod
    def stop_lesson_answers(lesson):
        stop = lesson.pop('stop', None)
        if stop:
            stop.set()
        for key in ('fetch_task', 'unlock_task'):
            task = lesson.pop(key, None)
            if task:
                task.cancel()
        for key in ('presentation', 'presentation_status', 'refresh', 'si', 'unlockedproblem', 'covers', 'problems', 'pending'):
            lesson.pop(key, None)

    async def listen_lesson(self, lessonId, lesson):
        flag_si = 1

        async def fetch(ppt_id):
            try:
                await self.fetch_presentation(lessonId, ppt_id)
            except Exception as exc:
                await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n课件处理失败: {exc}")

        self.stop_lesson_answers(lesson)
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
            if not self.lessonConfig['autoLocationCheckin']:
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
                "userid": lesson['userid'],
                "role": "student",
                "auth": lesson['Auth'],
                "lessonid": lessonId
            }
            await websocket.send(json.dumps(hello_message))
            lesson['websocket'] = websocket
            while time.time() - lesson['startTime'] < 36000:
                try:
                    server_response = await recv_json(websocket)
                except Exception:
                    self.stop_lesson_answers(lesson)
                    await close_location_checkin()
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 连接断开")
                    break
                op = server_response['op']
                if op in ("hello", "fetchtimeline", "showpresentation", "presentationupdated", "presentationcreated",
                          "showfinished", "slidenav", "unlockproblem", "extendtime"):
                    item = {}
                    if op in ("hello", "fetchtimeline"):
                        schedule_location_checkin()
                        item = next((s for s in reversed(server_response["timeline"]) if s.get("pres")), {})
                    elif op == "slidenav":
                        item = server_response["slide"]
                    elif op in ("unlockproblem", "extendtime"):
                        item = server_response["problem"]

                    ppt_id = server_response.get('presentation') or item.get('pres') or lesson.get('presentation')
                    refresh = op == "presentationupdated"
                    if ppt_id and (ppt_id != lesson.get('presentation') or refresh):
                        changed = 'presentation' in lesson
                        if changed:
                            self.stop_lesson_answers(lesson)
                            flag_si = 1
                        lesson['presentation'] = ppt_id
                        lesson['refresh'] = refresh
                        lesson['header'] = re.sub(r'PPT编号: .*?\n', f"PPT编号: {ppt_id}\n", lesson['header'])
                        if changed:
                            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 课件更新")
                    si = server_response.get("slideindex", item.get("si"))
                    if si is not None:
                        lesson['si'] = si
                    if server_response.get('unlockedproblem'):
                        lesson['unlockedproblem'] = server_response['unlockedproblem']
                    if op in ("unlockproblem", "extendtime"):
                        lesson.setdefault('pending', []).append(item['prob'])
                        self.schedule_unlocks(lessonId)
                elif op in ["notification"]:
                    for item in server_response.get('notifications', []):
                        if item.get('code') == 'location_checkin_need_sign':
                            schedule_location_checkin(notification=True)
                elif op in ["lessonfinished"]:
                    self.stop_lesson_answers(lesson)
                    await close_location_checkin()
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 下课了")
                    break
                task = lesson.get('fetch_task')
                if lesson.get('presentation') and not lesson.get('presentation_status') and (not task or task.done()):
                    lesson['fetch_task'] = asyncio.create_task(fetch(lesson['presentation']))
                if flag_si and lesson.get('si') in lesson.get('covers', []):
                    await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 正在播放PPT第{lesson['si']}页")
                    if self.lessonConfig['notifySlideChanges']:
                        del lesson['si']
                    else:
                        flag_si = 0
            await close_location_checkin()
            await asyncio.to_thread(self.msgmgr.sendMsg, f"{lesson['header']}\n消息: 连接关闭")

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

def lesson_question_key(page, problem):
    return exam_digest([int(page), {k: v for k, v in problem.items() if k not in ("score", "strict_options")}])

def import_lesson_reply(folder, questions):
    path = folder / "reply.txt"
    dest = folder / "model_results.json"
    if dest.exists() or not path.exists(): return
    # 只用旧版保存的题面核对旧答案。没有原题面时也标记迁移完成。
    answers = {}
    try:
        problems = ast.literal_eval((folder / "problems.txt").read_text(encoding="utf-8-sig"))
        reply = ast.literal_eval(path.read_text(encoding="utf-8-sig"))
        pages = {page: lesson_question_key(page, q) for page, q in problems.items()}
        pages = {page: k for page, k in pages.items() if k in questions}
        reply["result"] = [r for r in reply.get("result") or [] if isinstance(r, dict)
                           and isinstance(r.get("answer_dict"), dict) and {"score", "usedTime", "name"} <= r.keys()]
        answers = batch_results(reply, pages, {page: questions[k] for page, k in pages.items()})
    except (OSError, SyntaxError, ValueError, TypeError, KeyError, AttributeError):
        pass
    write_json(dest, answers)

def lesson_problems(slides):
    items, problems = {}, {}
    for slide in slides:
        if slide.get("problem") is None: continue
        page = int(slide["index"])
        problem = dict(slide["problem"], index=page)
        problem["problemType"] = int(problem["problemType"])
        if not problem.get("body"):
            shapes = (s for s in slide.get("shapes", []) if "Left" in s)
            problem["body"] = min(shapes, key=lambda s: s["Left"], default={}).get("Text") or "未知问题"
        options = problem.get("options") or []
        if any(not isinstance(o, dict) or not isinstance(o.get("key"), str) or not o["key"].strip() for o in options):
            problem["options"] = options = []
        items[slide["id"]] = problem
        problems[page] = {
            "problemType": problem["problemType"], "strict_options": True,
            "option_keys": [o["key"] for o in options],
            "option_values": [str(o["value"]) if o.get("value") is not None else "" for o in options],
            "num_blanks": len(problem.get("blanks") or []),
            "pollingCount": int(problem.get("pollingCount", 1)),
            "score": float(problem.get("score", 0)),
            "body": problem["body"] if problem["body"] != "未知问题" else ""
        }
    return items, problems

def lesson_questions(problems):
    questions = {}
    for page, q in problems.items():
        if q["problemType"] in (1, 2, 3, 6) and not q["option_keys"]: continue
        if q["problemType"] == 4 and not q["num_blanks"]: continue
        questions[lesson_question_key(page, q)] = dict(q, page=page)
    return questions

def lesson_pdf(folder):
    try:
        return Path(model_pdf_path(folder))
    except FileNotFoundError:
        return folder / "presentation.pdf"

def prepare_lesson_files(folder, slides, problems, stop, active=None):
    def running():
        return active() if active else not stop.is_set()

    pdf = lesson_pdf(folder)
    images = ("long.jpg", "grid.jpg", "rect.jpg")
    if not active and pdf.exists() and (not problems or all((folder / name).exists() for name in images)):
        return pdf
    missing = []
    for slide in slides:
        if not slide.get("cover") and not slide.get("lines"): continue
        try:
            with Image.open(folder / f"raw_{slide['index']}.jpg") as image:
                image.verify()
        except OSError:
            missing.append(slide)
    rebuild = False
    if missing and active:
        rebuild = prepare_cards_images(folder, missing, active)
    elif missing:
        download_images_to_folder(missing, folder, stop)
    if not running(): return
    # 上轮可能在补齐原图后中断，合成文件仍是旧版。
    latest = max((p.stat().st_mtime_ns for p in folder.glob("raw_*.jpg")), default=0) if active else 0

    def outdated(path):
        return rebuild or not path.exists() or (latest and path.stat().st_mtime_ns < latest)

    with TemporaryDirectory(dir=folder) as tmp:
        if outdated(pdf):
            path = Path(tmp) / "slides.pdf"
            images_to_pdf(folder, path, len(slides) if active else 0)
            if path.exists() and running():
                path.replace(pdf)
        if not problems: return pdf
        for kind, name in enumerate(images, 2):
            if not running(): return
            if outdated(folder / name):
                concat_vertical_cv(folder, kind, 100, list(problems), True, tmp)
                path = Path(tmp) / name
                if path.exists() and running():
                    path.replace(folder / name)
    return pdf

def batch_results(reply, pages, problems):
    results = {}
    for page, key in pages.items():
        values = normalize_page_answer(reply["best_answer"].get(page), problems[page])
        if values:
            votes = [[f"[{r['score']}, {r['usedTime']}] {r['name']}", r["answer_dict"][page]]
                     for r in reply.get("result", []) if page in r["answer_dict"]]
            results[key] = {"best": values, "votes": votes}
    return results

def _generate_batch(folder, questions, lesson):
    if lesson:
        # 课堂保留原始课件作为上下文，只请求本轮缺答页。
        pages = {q["page"]: key for key, q in questions.items()}
        problems = {page: questions[k] for page, k in pages.items()}
        reply = LLMManager().generateAnswer(folder, problems)
        return batch_results(reply, pages, problems)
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
        return batch_results(reply, pages, problems)

def complete_answer(result):
    return bool(result and all(result["best"]))

def valid_question(question, key):
    try:
        return isinstance(question, dict) and question_key(question) == key
    except (KeyError, TypeError, ValueError, AttributeError):
        return False

def cached_answers(folder, questions, lesson=False):
    cached = read_json(folder / "model_results.json")
    answers = {}
    for key, q in questions.items():
        result = cached.get(key)
        if not isinstance(result, dict): continue
        values = result.get("best")
        problem = q if lesson else exam_problem(q)
        if not values or normalize_page_answer(values, problem) != values: continue
        # 课堂的键已包含页码和选项顺序。考试另行核对首次选项顺序。
        if not lesson:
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

async def _run_batch(folder, questions, notify, lesson, title):
    try:
        answers = await asyncio.to_thread(_generate_batch, folder, questions, lesson)
        if answers:
            previous = cached_answers(folder, questions, lesson)
            registered = None if lesson else read_json(folder / "questions.json")
            path = folder / "model_results.json"
            cached = read_json(path)
            for key, result in answers.items():
                if not lesson:
                    q = questions[key]
                    if q != registered.get(key): continue
                    result["options"] = exam_digest(q["Options"])
                if key in previous and not complete_answer(previous[key]):
                    result["best"] = [a or b for a, b in zip(previous[key]["best"], result["best"])]
                cached[key] = result
            write_json(path, cached)
    except Exception as exc:
        error = f"{title} 模型处理失败: {exc}"
        if lesson:
            return error
        await asyncio.to_thread(notify, error)
    finally:
        now = time.monotonic()
        for key in questions:
            _model_tasks.pop((folder, key), None)
            _model_retry_after[folder, key] = now + 60

async def model_answers(folder, questions, notify=print, *, wait=True, lesson=False, title=None):
    answers = cached_answers(folder, questions, lesson)
    if not title:
        title = f"课件 {folder.name}" if lesson else f"试卷 {folder.parent.name}"
    if not any(model.get("enabled") for model in llm_models):
        if wait and any(not complete_answer(answers.get(k)) for k in questions):
            await asyncio.to_thread(notify, f"{title} 缺少答案，未启用模型")
        return answers
    now = time.monotonic()
    for pending_key, deadline in list(_model_retry_after.items()):
        if deadline <= now:
            del _model_retry_after[pending_key]
    pending, tasks = {}, set()
    for key, q in questions.items():
        if complete_answer(answers.get(key)): continue
        task = _model_tasks.get((folder, key))
        if task:
            tasks.add(task)
        elif (folder, key) not in _model_retry_after:
            if lesson and key in answers and q["problemType"] == 4:
                missing = [i for i, value in enumerate(answers[key]["best"], 1) if not value]
                q = dict(q, missing_blanks=missing)
            pending[key] = q
    if pending:
        task = asyncio.create_task(_run_batch(folder, pending, notify, lesson, title))
        for key in pending:
            _model_tasks[folder, key] = task
        tasks.add(task)
    if wait and tasks:
        errors = await asyncio.gather(*(asyncio.shield(t) for t in tasks))
        for error in errors:
            if error:
                await asyncio.to_thread(notify, error)
        return cached_answers(folder, questions, lesson)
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
        lesson = ykt.lessonIdDict.pop(lessonId, None)
        if lesson:
            ykt.stop_lesson_answers(lesson)

    asyncio.create_task(ykt.attend_lesson())

    try:
        ykt.courseList = await asyncio.to_thread(ykt.get_course_list)
        ykt.courseListFailed = False
    except Exception as exc:
        if not ykt.courseListFailed:
            ykt.courseListFailed = True
            hint = "，继续使用上次结果" if ykt.courseList else ""
            await asyncio.to_thread(ykt.msgmgr.sendMsg, f"班级列表获取失败{hint}: {exc}")

    if ykt.courseList:
        for option, poll in (("autoReadAnnouncements", ykt.poll_announcements),
                             ("autoOnlineLearning", ykt.poll_online_learning)):
            task = ykt.lessonTasks.get(option)
            if ykt.lessonConfig[option] and (task is None or task.done()):
                ykt.lessonTasks[option] = asyncio.create_task(poll())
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
    if any(u.examConfig["isSlave"] and u.examConfig["autoSubmitAnswers"] for u in ready):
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
    if not ykts:
        print("没有启用账号，请先在 config.json 中启用至少一个账号。")
        return
    sync_tasks = {}
    while True:
        await _handle_ykt_round(ykts, sync_tasks)
        await asyncio.sleep(30)
