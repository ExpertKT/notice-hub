"""把演示要用的待办、课表和常做的事塞进演示数据目录。

只写 NOTICEHUB_DATA_DIR 指向的那个目录；已经有待办就什么都不做，重复执行没有副作用。

待办走真实入库那条路：先插一条 QQ 群消息（含发送人、群名、原文），再用**同一个 msg_id**
当 task_key 建待办。页面的来源摘录行读的是 `source_text`，而它不是 tasks 表的列——由
store 用 task_key 去 messages 表按 msg_id 查出来，所以两者的 id 必须相等，否则卡片上那一行
永远是空的。

插完消息再 `mark_processed`：不然这台实例下一次摘要会把它们当成没处理过的群消息重新抽取一遍，
标题被改写成整句原文、还会多出候选待办。

地点不用种：内置地点表就是走读平面图量出来的真坐标，演示点名的博雅居、立功楼、
图文信息中心楼都在里面，不用再写一份 campus_poi.json 去盖。
"""
from __future__ import annotations

import datetime as dt
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from noticehub.bootstrap.cli import build_service  # noqa: E402
from noticehub.config import Settings  # noqa: E402
from noticehub.application.agent_plan import save_routines, save_schedule  # noqa: E402

# 一件待办 = 一条群消息 + 一条待办，msg_id 与 task_key 同值。
# 原文 40~80 字：像真群里发的那种短句，带具体时间与地点；太长了卡片上那行会被截。
# 「2023级计算机科学与技术一班（班委通知群）」这条长群名是故意留的压力样本，它会撑到第二行。
TASKS = (
    {
        "msg_id": "demo-msg-001",
        "summary": "交班会材料 立行楼302",
        "group_id": "720001001",
        "group_name": "2023级计算机科学与技术一班（班委通知群）",
        "sender_id": "10240001",
        "sender_name": "王老师",
        "content": "今晚八点前把班会材料送到立行楼302，一共三份，打印好交给值班班委，晚了他们就散会了。",
        "deadline": (0, "20:00"),
        "category": "urgent",
        "importance": 5,
    },
    {
        "msg_id": "demo-msg-002",
        "summary": "找同学拿材料 立德楼512",
        "group_id": "720001002",
        "group_name": "计科2023级三班",
        "sender_id": "10240002",
        "sender_name": "张子航",
        "content": "立德楼512的门禁卡放我桌上了，你下午四点前过来拿，四点以后我去上课就不在实验室了。",
        "deadline": None,
        "category": "action",
        "importance": 3,
    },
    {
        "msg_id": "demo-msg-003",
        "summary": "还书 图书馆",
        "group_id": "720001003",
        "group_name": "图书馆借阅提醒",
        "sender_id": "10240003",
        "sender_name": "李同学",
        "content": "图书馆三楼那本《大学物理》帮你续借到下周一了，还的时候直接放自助还书机就行，不用排队。",
        "deadline": None,
        "category": "info",
        "importance": 2,
    },
    {
        "msg_id": "demo-msg-004",
        "summary": "交大学物理实验报告 武进楼B203",
        "group_id": "720001004",
        "group_name": "大学物理实验（周二下午）",
        "sender_id": "10240004",
        "sender_name": "助教 王志远",
        "content": "第 4 次实验报告 10 页以内，明天 18:00 前放到武进楼 B203 门口的文件袋里，迟交按 0 分处理。",
        "deadline": (1, "18:00"),
        "category": "academic",
        "importance": 4,
    },
    {
        "msg_id": "demo-msg-005",
        "summary": "取生活用品 1号楼",
        "group_id": "720001005",
        "group_name": "博雅居3栋",
        "sender_id": "10240005",
        "sender_name": "陈阿姨",
        "content": "快递架第二格有个你的小包裹，我顺手带上来了，晚上七点以后来 1 号楼 302 拿。",
        "deadline": None,
        "category": "info",
        "importance": 2,
    },
)

WEEKDAYS = "一二三四五六日"

# 课表按「今天」写，演示哪天打开都有课。最后一节 15:40 在立德楼下课。
# 以下任务和房号是演示样本，不表示这些楼里的真实办事窗口。
LESSONS = (
    "08:00-09:40 高等数学 立行楼302",
    "10:00-11:40 大学物理 武进楼B203",
    "14:00-15:40 程序设计基础 立德楼401",
)


def _deadline(spec) -> str:
    if not spec:
        return ""
    offset, clock = spec
    return f"{(date.today() + dt.timedelta(days=offset)).isoformat()} {clock}"


def main() -> int:
    env_file = os.environ.get("NOTICEHUB_ENV_FILE")
    settings = Settings.from_env(env_file=Path(env_file) if env_file else None)
    service = build_service(settings, console=False)
    store = service.store

    existing = store.list_tasks(statuses=("open",), limit=1)
    if existing:
        print("演示数据已存在，跳过")
        return 0

    for item in TASKS:
        text = item["content"]
        store.insert_message(
            msg_id=item["msg_id"],
            group_id=item["group_id"],
            group_name=item["group_name"],
            sender_id=item["sender_id"],
            sender_name=item["sender_name"],
            content=text,
            source_text=text,
        )
        store.upsert_task(
            task_key=item["msg_id"],
            summary=item["summary"],
            deadline=_deadline(item["deadline"]),
            groups=(item["group_name"],),
            sender=item["sender_name"],
            category=item["category"],
            importance=item["importance"],
            confidence=1.0,
            source="qqbot",
            classification_reason="演示数据：按群消息原文入库",
        )
    # 这批消息已经是待办了，别让摘要流程再抽一遍（否则标题被改写成整句原文、还多出候选）。
    store.mark_processed([item["msg_id"] for item in TASKS], 0)

    day = WEEKDAYS[date.today().isoweekday() - 1]
    text = "\n".join(f"周{day} {item}" for item in LESSONS)
    save_schedule(settings, {"text": text})
    save_routines(settings, {"action": "add", "title": "第一餐厅 吃饭", "minutes": 30})
    print(f"演示数据写好了：{len(TASKS)} 件待办（各带一条群消息）、3 节课、1 个常做的事 → {settings.data_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
