"""给比赛演示实例重种一份「像真学生日常」的待办数据。

只写 `--data-dir`（默认取 NOTICEHUB_DATA_DIR，再退到 live-457）指向的数据目录，
先清掉旧的待办/消息再种，可以重复跑。

三条口径（照 demo/seed.py 的路子，理由也在那里写过）：
- 待办走真实入库那条路：先插一条原始消息，再用**同一个 msg_id** 当 task_key 建待办，
  否则卡片上「来源摘录」那行永远是空的（source_text 由 store 用 task_key 去 messages 表查）。
- 插完消息必须 mark_processed，不然这台实例下一次摘要会把它们再抽一遍，标题被改写成整句原文、
  还多出一堆候选。
- created_at 在 _UPSERT_TASK 的 ON CONFLICT 里没有，插入之后再用 UPDATE 回填成「几小时前 /
  昨天 / 上周」，不然 30 条全是同一秒，列表看不出先后。

地点一律用内置地点表里的真名字（campus.py DEFAULT_POIS），不造楼名。
「交大学物理实验报告」故意不种：那一件留给录制时现说，用来触发 create + 顺路规划。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from noticehub.application.agent_plan import save_here, save_routines, save_schedule  # noqa: E402
from noticehub.application.tasks import list_task_board  # noqa: E402
from noticehub.config import Settings  # noqa: E402
from noticehub.infrastructure.sqlite.store import Store  # noqa: E402
from noticehub.timeutil import now_local  # noqa: E402

DEFAULT_DATA_DIR = Path(r"F:\qq-notice-hub\nh-tmp\live-457")
WIN_PATH = Path(r"F:\qq-notice-hub\nh-tmp\live-457\digest.sqlite3")

# 渠道：qqbot = QQ 群/私聊，wechat = 微信，manual = 手动添加。
# `when`：("at", -1, "21:00") 昨天已过点；("at", 0, "17:00") 今天；("at", 1, "10:00") 明天；
#         ("at", 8, "17:00") 八天后；None = 不设截止。`ago` 是 created_at 距今小时数。
TASKS = (
    # ── 今天 6 件（含 1 件已过点、1 件今晚 23:00 前后）
    {
        "msg_id": "need-demo-001",
        "summary": "打印开题报告三份 图文信息中心楼",
        "group_id": "710100101", "group_name": "2024级计科1班",
        "sender_id": "21001", "sender_name": "周明（班长）", "source": "qqbot",
        "content": "开题报告周五要交，别拖到最后一天：三份纸质，图文信息中心一楼自助打印，封面用学院模板。",
        "when": ("at", -1, "21:00"), "ago": 30.0,
        "category": "action", "importance": 5,
    },
    {
        "msg_id": "need-demo-002",
        "summary": "交数字电路实验报告 立功楼B203",
        "group_id": "710100202", "group_name": "电子信息实验（周一）",
        "sender_id": "21002", "sender_name": "助教 陈骁", "source": "qqbot",
        "content": "第 5 次实验报告今天下午 5 点前放到立功楼 B203 门口的文件袋，波形图要手画，迟交不算分。",
        "when": ("at", 0, "17:00"), "ago": 26.0,
        "category": "academic", "importance": 4,
    },
    {
        "msg_id": "need-demo-003",
        "summary": "取快递 博雅居快递驿站",
        "group_id": "710100303", "group_name": "与 陈阿姨 的私聊",
        "sender_id": "21003", "sender_name": "陈阿姨", "source": "qqbot",
        "content": "你的两个包裹放博雅居驿站二排架子了，驿站晚上十一点关门，回来顺路拿一下。",
        "when": ("at", 0, "22:40"), "ago": 16.0,
        "category": "info", "importance": 2,
    },
    {
        "msg_id": "need-demo-004",
        "summary": "交班费 55 元 1号楼",
        "group_id": "710100101", "group_name": "2024级计科1班",
        "sender_id": "21004", "sender_name": "生活委员 赵蕊", "source": "qqbot",
        "content": "本学期班费 55 元，今晚八点前转给我或者直接来 1 号楼 208 交现金，名单我明早报给辅导员。",
        "when": ("at", 0, "20:00"), "ago": 72.0,
        "category": "urgent", "importance": 4,
    },
    {
        "msg_id": "need-demo-005",
        "summary": "还书《数据结构》图书馆",
        "group_id": "710100404", "group_name": "图书馆借阅提醒",
        "sender_id": "21005", "sender_name": "图书馆", "source": "qqbot",
        "content": "《数据结构（C 语言版）》应还日期今天，图书馆一楼自助还书机 24 小时可用，逾期每天 0.1 元。",
        "when": ("at", 0, "18:30"), "ago": 50.0,
        "category": "info", "importance": 3,
    },
    {
        "msg_id": "need-demo-006",
        "summary": "蓝桥杯省赛报名 立德楼108",
        "group_id": "710100505", "group_name": "院学生会",
        "sender_id": "21006", "sender_name": "科创部 李昊", "source": "qqbot",
        "content": "蓝桥杯省赛报名今晚 19:00 截止，报名费学院统一垫付，要报的把学号姓名发我，填表在立德楼 108。",
        "when": ("at", 0, "19:00"), "ago": 20.0,
        "category": "academic", "importance": 5,
    },
    # ── 明天 3 件
    {
        "msg_id": "need-demo-007",
        "summary": "毕设开题答辩 立德楼512",
        "group_id": "710100606", "group_name": "毕设-张老师组",
        "sender_id": "21007", "sender_name": "张老师", "source": "qqbot",
        "content": "明天下午两点开题答辩，立德楼 512，每人讲 8 分钟，PPT 拷到讲台电脑，提前十分钟到。",
        "when": ("at", 1, "14:00"), "ago": 28.0,
        "category": "academic", "importance": 5,
    },
    {
        "msg_id": "need-demo-008",
        "summary": "实习面试 立功楼305",
        "group_id": "wx-788001", "group_name": "实验室通知群",
        "sender_id": "21008", "sender_name": "王师姐", "source": "wechat",
        "content": "明天上午十点实习面试，地点立功楼 305，带上纸质简历两份，提前五分钟到门口等。",
        "when": ("at", 1, "10:00"), "ago": 22.0,
        "category": "urgent", "importance": 5,
    },
    {
        "msg_id": "need-demo-009",
        "summary": "打印宣讲会材料 图文信息中心楼",
        "group_id": "710100505", "group_name": "院学生会",
        "sender_id": "21009", "sender_name": "秘书处 孙悦", "source": "qqbot",
        "content": "宣讲会材料 20 份，明早八点半前去图文信息中心二楼打印装订，经费我事后报销。",
        "when": ("at", 1, "08:30"), "ago": 12.0,
        "category": "action", "importance": 3,
    },
    # ── 本周其余 5 件
    {
        "msg_id": "need-demo-010",
        "summary": "交课程设计选题表 武进楼A201",
        "group_id": "710100707", "group_name": "软件工程课程群",
        "sender_id": "21010", "sender_name": "刘老师", "source": "qqbot",
        "content": "课程设计选题表本周三下午四点前交到武进楼 A201 讲台，两人一组，题目自己商量定了再写。",
        "when": ("at", 2, "16:00"), "ago": 34.0,
        "category": "action", "importance": 3,
    },
    {
        "msg_id": "need-demo-011",
        "summary": "体测补测 运动场",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21011", "sender_name": "辅导员 高峰", "source": "qqbot",
        "content": "体测没过的同学本周四上午九点运动场补测，带学生证，穿运动鞋，下雨顺延到周五。",
        "when": ("at", 3, "09:00"), "ago": 60.0,
        "category": "info", "importance": 3,
    },
    {
        "msg_id": "need-demo-012",
        "summary": "学生会例会 立言楼204",
        "group_id": "710100505", "group_name": "院学生会",
        "sender_id": "21012", "sender_name": "主席 郑好", "source": "qqbot",
        "content": "周四晚上七点立言楼 204 开例会，各部长带一页总结，别迟到，上次三个人迟到被点名了。",
        "when": ("at", 3, "19:00"), "ago": 44.0,
        "category": "action", "importance": 2,
    },
    {
        "msg_id": "need-demo-013",
        "summary": "组会汇报 立功楼406",
        "group_id": "wx-788001", "group_name": "实验室通知群",
        "sender_id": "21013", "sender_name": "王师姐", "source": "wechat",
        "content": "周五下午三点组会，立功楼 406，轮到你和李辰讲进展，提前把图发群里。",
        "when": ("at", 4, "15:00"), "ago": 18.0,
        "category": "academic", "importance": 3,
    },
    {
        "msg_id": "need-demo-014",
        "summary": "归还实验箱 武进楼B105",
        "group_id": "710100202", "group_name": "电子信息实验（周一）",
        "sender_id": "21014", "sender_name": "助教 陈骁", "source": "qqbot",
        "content": "实验箱周五上午十一点前还回武进楼 B105，元件清点缺件的按价赔，别拖到下周一。",
        "when": ("at", 5, "11:00"), "ago": 40.0,
        "category": "action", "importance": 2,
    },
    # ── 本月下旬 5 件（本周窗口天内 1 件，其余落「以后」栏）
    {
        "msg_id": "need-demo-015",
        "summary": "六级报名缴费 教务处",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21015", "sender_name": "教务 吕老师", "source": "qqbot",
        "content": "英语六级报名费本周六晚 23:00 前交，逾期系统关闭，教务处窗口工作日中午也开。",
        "when": ("at", 6, "23:00"), "ago": 30.0,
        "category": "urgent", "importance": 4,
    },
    {
        "msg_id": "need-demo-016",
        "summary": "退补选课截止",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21016", "sender_name": "教务 吕老师", "source": "qqbot",
        "content": "本学期退补选课下周三 17:00 截止，想改课表的这两天自己上教务系统操作，过时不补。",
        "when": ("at", 8, "17:00"), "ago": 55.0,
        "category": "urgent", "importance": 5,
    },
    {
        "msg_id": "need-demo-017",
        "summary": "大创中期材料 图文信息中心楼",
        "group_id": "710100909", "group_name": "大创项目组",
        "sender_id": "21017", "sender_name": "队长 吴桐", "source": "qqbot",
        "content": "大创中期报告和两张实验照片，月底前交到图文信息中心 4 楼项目办，我汇总上交。",
        "when": ("at", 6, "16:00"), "ago": 26.0,
        "category": "academic", "importance": 4,
    },
    {
        "msg_id": "need-demo-018",
        "summary": "交实践学分认定表 立德楼108",
        "group_id": "710100101", "group_name": "2024级计科1班",
        "sender_id": "21018", "sender_name": "周明（班长）", "source": "qqbot",
        "content": "暑期实践学分认定表下周五中午前交立德楼 108，要盖章的先找单位盖章再交，别自己签。",
        "when": ("at", 10, "11:00"), "ago": 90.0,
        "category": "action", "importance": 3,
    },
    {
        "msg_id": "need-demo-019",
        "summary": "缴下月电费 1号楼",
        "group_id": "manual", "group_name": "手动添加",
        "sender_id": "me", "sender_name": "我", "source": "manual",
        "content": "下月电费 1 号楼 208，支付宝生活缴费里交，别等到断电。",
        "when": ("at", 12, "20:00"), "ago": 6.0,
        "category": "action", "importance": 3,
    },
    # ── 无截止的长期 3 件
    {
        "msg_id": "need-demo-020",
        "summary": "找导师确认毕设方向 立功楼",
        "group_id": "wx-788001", "group_name": "实验室通知群",
        "sender_id": "21020", "sender_name": "张老师", "source": "wechat",
        "content": "毕设方向不急，但越早定越好，你有空来立功楼 402 找我聊十五分钟，把想做的说清楚。",
        "when": None, "ago": 80.0,
        "category": "academic", "importance": 4,
    },
    {
        "msg_id": "need-demo-021",
        "summary": "整理实习简历投递记录",
        "group_id": "manual", "group_name": "手动添加",
        "sender_id": "me", "sender_name": "我", "source": "manual",
        "content": "把投过的公司、岗位、时间列个表，面试前好回看，别再重复投同一家。",
        "when": None, "ago": 8.0,
        "category": "action", "importance": 3,
    },
    {
        "msg_id": "need-demo-022",
        "summary": "补看《概率论》第六章 图书馆",
        "group_id": "710100707", "group_name": "软件工程课程群",
        "sender_id": "21022", "sender_name": "刘老师", "source": "qqbot",
        "content": "第六章大数定律考试要考，课上没讲完，自己看一遍，图书馆五楼有那本习题册。",
        "when": None, "ago": 100.0,
        "category": "info", "importance": 2,
    },
    # ── 已完成 4 件
    {
        "msg_id": "need-demo-023",
        "summary": "交上机作业 立功楼机房",
        "group_id": "710100707", "group_name": "软件工程课程群",
        "sender_id": "21010", "sender_name": "刘老师", "source": "qqbot",
        "content": "第三次上机作业交到机房服务器 /submit 目录，文件名写学号。",
        "when": ("at", -1, "12:00"), "ago": 30.0, "status": "done", "done_ago": 20.0,
        "category": "action", "importance": 3,
    },
    {
        "msg_id": "need-demo-024",
        "summary": "图书馆座位续时 图书馆",
        "group_id": "710100404", "group_name": "图书馆借阅提醒",
        "sender_id": "21005", "sender_name": "图书馆", "source": "qqbot",
        "content": "四楼自习座位今天到期，要到一楼服务台续时，或者重新在系统里约。",
        "when": ("at", -1, "09:00"), "ago": 34.0, "status": "done", "done_ago": 26.0,
        "category": "info", "importance": 2,
    },
    {
        "msg_id": "need-demo-025",
        "summary": "领补办的校园卡 图文信息中心楼",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21011", "sender_name": "辅导员 高峰", "source": "qqbot",
        "content": "补办的校园卡到了，图文信息中心一楼卡务中心领，带身份证，工作时间到下午四点半。",
        "when": ("at", -2, "16:00"), "ago": 52.0, "status": "done", "done_ago": 44.0,
        "category": "action", "importance": 3,
    },
    {
        "msg_id": "need-demo-026",
        "summary": "交班会签到表 立言楼",
        "group_id": "710100101", "group_name": "2024级计科1班",
        "sender_id": "21001", "sender_name": "周明（班长）", "source": "qqbot",
        "content": "上次班会的签到表交到立言楼辅导员办公室，交给高老师本人。",
        "when": ("at", -2, "10:00"), "ago": 56.0, "status": "done", "done_ago": 48.0,
        "category": "action", "importance": 2,
    },
    # ── 被忽略 2 件（不进行程，只留在库里）
    {
        "msg_id": "need-demo-027",
        "summary": "转发宿舍检查通知 11号楼",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21011", "sender_name": "辅导员 高峰", "source": "qqbot",
        "content": "下周宿舍安全卫生检查，请各寝室自查，转发到班群让大家都看一下。",
        "when": ("at", 2, "18:00"), "ago": 46.0, "status": "dismissed",
        "category": "info", "importance": 2,
    },
    {
        "msg_id": "need-demo-028",
        "summary": "听讲座（可选） 图文信息中心楼",
        "group_id": "710100505", "group_name": "院学生会",
        "sender_id": "21006", "sender_name": "科创部 李昊", "source": "qqbot",
        "content": "周三下午有个人工智能讲座，自愿参加，不点名，感兴趣的去图文信息中心报告厅。",
        "when": ("at", 2, "14:00"), "ago": 70.0, "status": "dismissed",
        "category": "info", "importance": 1,
    },
    # ── 候选 3 件（待用户确认）
    {
        "msg_id": "need-demo-029",
        "summary": "下周三企业宣讲会 图文信息中心楼",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21011", "sender_name": "辅导员 高峰", "source": "qqbot",
        "content": "下周三下午有企业宣讲会，感兴趣可以来图文信息中心报告厅看看。",
        "when": ("at", 9, "15:00"), "ago": 14.0, "status": "candidate", "confidence": 0.62,
        "candidate_reason": "没写要不要你去，只是提了一句，先别当待办。",
        "category": "info", "importance": 2,
    },
    {
        "msg_id": "need-demo-030",
        "summary": "奶茶拼单 8号楼",
        "group_id": "710100303", "group_name": "与 陈阿姨 的私聊",
        "sender_id": "21003", "sender_name": "陈阿姨", "source": "qqbot",
        "content": "我和隔壁寝室拼奶茶，你要不要来一份，送到 8 号楼楼下。",
        "when": None, "ago": 3.0, "status": "candidate", "confidence": 0.51,
        "candidate_reason": "是问你一句，没说什么时候办，认成待办会烦人。",
        "category": "info", "importance": 1,
    },
    {
        "msg_id": "need-demo-031",
        "summary": "签字交体测成绩单 立德楼",
        "group_id": "710100808", "group_name": "辅导员通知群",
        "sender_id": "21011", "sender_name": "辅导员 高峰", "source": "qqbot",
        "content": "月底前把体测成绩单签字交到立德楼辅导员办公室，具体哪天还没定。",
        "when": ("at", 7, "17:00"), "ago": 24.0, "status": "candidate", "confidence": 0.67,
        "candidate_reason": "截止日说得含糊（月底前），先让你确认。",
        "category": "action", "importance": 3,
    },
)

LESSONS = (
    "08:00-09:40 高等数学 立功楼302",
    "10:00-11:40 数字电路 武进楼B203",
    "14:00-15:40 软件工程 立德楼401",
    "16:00-17:40 大学物理实验 武进楼B105",
)

ROUTINES = (
    {"title": "第一餐厅 吃饭", "place": "第一餐厅", "minutes": 30},
    {"title": "图书馆 自习", "place": "图书馆", "minutes": 90},
    {"title": "运动场 跑步", "place": "运动场", "minutes": 40},
    {"title": "博雅居 取快递", "place": "博雅居", "minutes": 15},
)

HERE = "立功楼"
WEEKDAYS = "一二三四五六日"

# 推送页读的是 digests 表。没有记录时整页只剩「还没有推送记录」一句，
# 所以演示库要种几条真推送：正文按后端约定写（抬头 / 来源统计 / 编号条目 / 缩进明细），
# 群名与地点都取 TASKS 里的真名字，页面解析出来才和真跑一遍的样子一致。
NOTICE_TITLES = {"urgent": "紧急推送", "window": "定时摘要"}
NOTICES = (
    {
        "kind": "urgent",
        "ago": 3.0,
        "groups": "毕设-张老师组、辅导员通知群",
        "messages": 6,
        "items": (
            (
                "开题答辩提前到今天下午两点 立德楼512",
                (("截止", "今天 14:00"), ("需做", "提前十分钟到，PPT 拷到讲台电脑，讲 8 分钟")),
            ),
            (
                "交班费 55 元",
                (("截止", "今天 20:00"), ("需做", "转给生活委员，或去 1 号楼 208 交现金")),
            ),
        ),
    },
    {
        "kind": "window",
        "ago": 9.0,
        "groups": "软件工程课程群、图书馆借阅提醒、实验室通知群",
        "messages": 23,
        "items": (
            (
                "软件工程课程设计报告 交电子版",
                (("截止", "周五 23:59"), ("需做", "按模板排版，文档与源码打一个 zip 传课程群")),
            ),
            (
                "借的三本书下周一到期",
                (("截止", "下周一 18:00"), ("需做", "去图书馆一楼自助机续借，或直接还掉")),
            ),
            (
                "实验室安全考试 线上答题",
                (("截止", "本周日 22:00"), ("需做", "学校实验平台，80 分及格，可重考两次")),
            ),
        ),
    },
    {
        "kind": "window",
        "ago": 20.0,
        "groups": "大创项目组、院学生会",
        "messages": 15,
        "items": (
            (
                "大创中期材料 立项书要盖章",
                (("截止", "周四 17:00"), ("需做", "打印三份，找指导老师签字后交到 2 号楼 306")),
            ),
            (
                "迎新晚会志愿者 报名",
                (("截止", "本周三 12:00"), ("需做", "在院学生会群里接龙，备注可到场的时间段")),
            ),
        ),
    },
)


def _deadline(spec, now: dt.datetime) -> str:
    if not spec:
        return ""
    _, offset, clock = spec
    day = now.date() + dt.timedelta(days=int(offset))
    return "%s %s" % (day.isoformat(), clock)


def _notice_body(notice, now: dt.datetime) -> str:
    """按 page.html parseNoticeBody 的行格式拼摘要正文。"""
    stamp = now - dt.timedelta(hours=float(notice["ago"]))
    lines = ["【%s】%s" % (NOTICE_TITLES[notice["kind"]], stamp.strftime("%Y-%m-%d %H:%M"))]
    lines.append(
        "%s · %d 条消息 · %d 条重点" % (notice["groups"], int(notice["messages"]), len(notice["items"]))
    )
    for index, (title, details) in enumerate(notice["items"], 1):
        lines.append("")
        lines.append("%d. %s" % (index, title))
        for label, value in details:
            lines.append("   %s：%s" % (label, value))
    return "\n".join(lines) + "\n"


def _wipe(store: Store) -> None:
    with store._connect() as connection:  # noqa: SLF001 - 脚本自己的库，清表用最短的路
        # 顺序不能反：processed.msg_id 外键指向 messages，task_events 指向 tasks。
        for table in ("processed", "task_events", "tasks", "digests", "messages"):
            connection.execute("DELETE FROM %s" % table)


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="给比赛演示实例重种一份像真学生的待办数据")
    parser.add_argument("--data-dir", default=os.environ.get("NOTICEHUB_DATA_DIR") or str(DEFAULT_DATA_DIR))
    parser.add_argument("--db", default="", help="直接指定 digest.sqlite3（默认 <data-dir>/digest.sqlite3）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir)
    db_path = Path(args.db) if args.db else data_dir / "digest.sqlite3"
    if not db_path.exists():
        print("找不到数据库：%s（演示实例的数据目录对吗？）" % db_path)
        return 2
    settings = Settings(data_dir=data_dir)
    store = Store(db_path)
    now = now_local()

    _wipe(store)
    for item in TASKS:
        text = item["content"]
        stamp = now - dt.timedelta(hours=float(item["ago"]))
        store.insert_message(
            msg_id=item["msg_id"],
            group_id=item["group_id"],
            group_name=item["group_name"],
            sender_id=item["sender_id"],
            sender_name=item["sender_name"],
            content=text,
            source_text=text,
            source=item["source"],
            ts=stamp,
            received_at=stamp,
        )
        store.upsert_task(
            task_key=item["msg_id"],
            summary=item["summary"],
            deadline=_deadline(item.get("when"), now),
            groups=(item["group_name"],),
            sender=item["sender_name"],
            evidence=text,
            category=item["category"],
            importance=item["importance"],
            confidence=float(item.get("confidence") or 1.0),
            source=item["source"],
            status=str(item.get("status") or "open"),
            classification_reason=str(item.get("candidate_reason") or "演示数据：按消息原文入库"),
        )
        # created_at / done_at / dismissed_at 都不在 upsert 的列里，回填一次。
        with store._connect() as connection:  # noqa: SLF001
            connection.execute(
                "UPDATE tasks SET created_at = ?, updated_at = ? WHERE task_key = ?",
                (stamp.isoformat(timespec="seconds"), stamp.isoformat(timespec="seconds"), item["msg_id"]),
            )
            if item.get("done_ago"):
                done = (now - dt.timedelta(hours=float(item["done_ago"]))).isoformat(timespec="seconds")
                connection.execute("UPDATE tasks SET done_at = ? WHERE task_key = ?", (done, item["msg_id"]))
            if item.get("status") == "dismissed":
                gone = (now - dt.timedelta(hours=2.0)).isoformat(timespec="seconds")
                connection.execute(
                    "UPDATE tasks SET dismissed_at = ? WHERE task_key = ?", (gone, item["msg_id"])
                )
    # 这批消息已经是待办/候选了，别让摘要流程再抽一遍。
    store.mark_processed([item["msg_id"] for item in TASKS], 0)

    for notice in NOTICES:
        stamp = now - dt.timedelta(hours=float(notice["ago"]))
        store.insert_digest(
            kind=notice["kind"],
            window_start=(stamp - dt.timedelta(minutes=30)).isoformat(timespec="seconds"),
            window_end=stamp.isoformat(timespec="seconds"),
            body=_notice_body(notice, now),
            payload=[title for title, _details in notice["items"]],
            message_count=int(notice["messages"]),
            llm_used=True,
        )
    store.meta_set("last_push_at", (now - dt.timedelta(hours=float(NOTICES[0]["ago"]))).isoformat(timespec="seconds"))

    day = WEEKDAYS[now.date().isoweekday() - 1]
    save_schedule(settings, {"text": "\n".join("周%s %s" % (day, item) for item in LESSONS)})
    routines_path = data_dir / "campus_routines.json"
    if routines_path.exists():
        routines_path.unlink()  # 常做事项是本脚本的地盘，重跑一律重建
    for routine in ROUTINES:
        save_routines(settings, dict(routine, action="add"))
    save_here(settings, {"place": HERE})

    board = list_task_board(store, settings, now=now)
    print("写好 %d 条 → %s" % (len(TASKS), db_path))
    print("推送记录 %d 条 → 推送页「共 %d 条摘要」" % (len(NOTICES), len(store.recent_digests(limit=8))))
    print("抬头：%s" % board["headline"])
    for key in ("today", "week", "later", "done", "candidates"):
        print("  %-10s %d" % (key, len(board[key])))
    for key in ("today", "week", "later"):
        print("[%s]" % key)
        for row in board[key]:
            print(
                "  #%-3s %-28s %-17s %-14s %s"
                % (
                    row["id"],
                    row["summary"],
                    row.get("deadline_text") or "无",
                    "、".join(row.get("groups") or []) or "-",
                    row.get("created_at") or "",
                )
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())