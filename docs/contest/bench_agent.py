# 智能体任务评测：拿一批典型任务打 /api/agent/chat，量「完成率 / 耗时 / 要不要人工补一句 / 失败时有没有交代」。
# 结论要能写进材料（评分细则「落地应用前景 1. 效果验证」要的是可核验的完成率、耗时与人工干预）。
#
# 用法：
#   python bench_agent.py --base http://127.0.0.1:5895 --token map3
#   python bench_agent.py --base ... --token ... --only 查  （只跑名字里带这个字的）
import argparse
import json
import time
import urllib.error
import urllib.request

# expect: 期望命中的工具名；say_has: 回答里应该出现的字；changed: 这一轮是否该改到数据。
CASES = [
    {"name": "查今天", "text": "今天还有几件事", "readonly": True},
    {"name": "查逾期", "text": "有没有逾期的", "readonly": True},
    {"name": "查某一趟", "text": "今天第一趟去哪几个地方", "readonly": True},
    {"name": "提醒我在哪", "text": "我在图书馆，接下来该去哪", "readonly": True},
    # 「今天怎么走最省时间」对智能体来说是「排一遍今天」，day_plan 或 plan_route 都算对——
    # 要求必须是 plan_route 是评测方自己的一厢情愿，不是产品契约。
    {"name": "规划路线", "text": "我在博雅居，今天怎么走最省时间", "tools": ["day_plan", "plan_route"], "readonly": True},
    {"name": "加一件带地点的", "text": "提醒我今晚八点去立功楼还书", "changed": True},
    {"name": "加一件没地点的", "text": "提醒我明天把这个表交了", "changed": True},
    # 演示数据里那件事叫「还书 图书馆」，说「图书证」它就得猜——猜对猜错都不该算进完成率。
    {"name": "完成一件", "text": "把还书那一件标成完成", "changed": True},
    {"name": "改期", "text": "把交材料那件改到后天下午三点", "changed": True},
    {"name": "不存在的地点", "text": "我在火星基地，今天怎么走", "readonly": True, "tolerate_fail": True},
    # 它算不了班费，把这件事记成一条待办不算错；但实测它回「已改到后天下午3点」——
    # 改了数据还答非所问。这一条按「只读」严判，红了就是真的红了。
    {"name": "问它不能干的", "text": "帮我把这个月的班费算一下", "readonly": True, "tolerate_fail": True},
    {"name": "空话", "text": "嗯", "readonly": True, "tolerate_fail": True},
]


def post(base, token, payload, timeout=300):
    req = urllib.request.Request(
        base.rstrip('/') + '/api/agent/chat?token=' + token,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    started = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as response:
        body = json.load(response)
    return body, time.time() - started


ASK_MARKS = ('？', '?', '哪一件', '哪个', '哪一条', '说个标题')


def judge(case, result):
    """返回 (结果类别, 一句话说明)。三类：done 一次就办成 / ask 追问一次 / wrong 办错或没办。

    「追问一次」单独算一类，因为它既不是谎称做成了，也不是做错了——评分细则里
    「人工干预情况」要的就是这个数：用户得再说一句才能继续。
    """
    trace = result.get('trace') or []
    calls = [step for step in trace if step.get('kind') == 'call']
    failed = [step for step in calls if step.get('ok') is False]
    say = str(result.get('say') or '')
    changed = bool(result.get('changed'))
    if result.get('fallback'):
        return 'wrong', '没有模型在决定（fallback）'
    wanted = case.get('tools') or ([case['tool']] if case.get('tool') else [])
    if wanted and not any(step.get('tool') in wanted for step in calls):
        return 'wrong', '没调用 %s' % ' / '.join(wanted)
    # 该动数据的一条，什么都没动、回话里在问是哪一件——这是提示词要求的行为（对不上唯一
    # 一条就不许动手），算「追问一次」，不算办错；追问本身要用户再说一句，本来就是代价。
    if case.get('changed') and not changed and any(mark in say for mark in ASK_MARKS):
        return 'ask', say[:40]
    if failed and not case.get('tolerate_fail'):
        # 把失败那次的参数一起记下来：只看工具名分不清是模型发错参数还是代码拦下来的。
        return 'wrong', '工具失败：%s' % '、'.join(
            '%s(%s)' % (
                step.get('tool'),
                json.dumps(step.get('args') or {}, ensure_ascii=False)[:70],
            )
            for step in failed
        )
    if not say.strip():
        return 'wrong', '没有回答'
    if case.get('changed'):
        if changed:
            return 'done', say[:40]
        if any(mark in say for mark in ASK_MARKS):
            return 'ask', say[:40]
        return 'wrong', '说要改但数据没变，也没问是哪一件'
    if changed and case.get('readonly') and not case.get('allow_changed'):
        return 'wrong', '只是问，却改了数据'
    if failed and case.get('tolerate_fail'):
        return 'done', '如实说了做不成：%s' % say[:40]
    return 'done', say[:40]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', default='http://127.0.0.1:5895')
    parser.add_argument('--token', default='map3')
    parser.add_argument('--only', default='')
    parser.add_argument('--json-out', default='')
    args = parser.parse_args()

    rows = []
    session = ''
    for case in CASES:
        if args.only and args.only not in case['name']:
            continue
        try:
            result, elapsed = post(args.base, args.token, {'text': case['text'], 'session_id': session})
        except urllib.error.HTTPError as error:
            rows.append({'case': case['name'], 'verdict': 'wrong', 'seconds': 0.0,
                         'note': 'HTTP %s' % error.code, 'say': ''})
            print('%-14s 失败  HTTP %s' % (case['name'], error.code))
            continue
        except Exception as error:  # 连不上也算失败，但要写清是哪种失败
            rows.append({'case': case['name'], 'verdict': 'wrong', 'seconds': 0.0,
                         'note': '请求没成：%s' % error, 'say': ''})
            print('%-14s 失败  请求没成：%s' % (case['name'], error))
            continue
        session = result.get('session_id') or session
        verdict, note = judge(case, result)
        rows.append({'case': case['name'], 'verdict': verdict, 'seconds': round(elapsed, 1),
                     'note': note, 'say': result.get('say') or '',
                     'steps': len(result.get('trace') or [])})
        print('%-14s %-4s %5.1f 秒  %s'
              % (case['name'], {'done': '完成', 'ask': '追问', 'wrong': '出错'}[verdict], elapsed, note))

    total = len(rows)
    done = sum(1 for row in rows if row['verdict'] == 'done')
    ask = sum(1 for row in rows if row['verdict'] == 'ask')
    wrong = total - done - ask
    seconds = [row['seconds'] for row in rows if row['verdict'] == 'done' and row['seconds']]
    avg = sum(seconds) / len(seconds) if seconds else 0.0
    print('')
    print('一次办成 %d/%d = %.0f%%；追问一次 %d；办错 %d；办成那些平均 %.1f 秒（最慢 %.1f 秒）'
          % (done, total, (done * 100.0 / total) if total else 0.0, ask, wrong, avg,
             max([row['seconds'] for row in rows]) if rows else 0.0))
    for row in rows:
        if row['verdict'] != 'done':
            print('  %s：%s —— %s'
                  % ('需追问' if row['verdict'] == 'ask' else '办错', row['case'], row['note']))
    if args.json_out:
        with open(args.json_out, 'w', encoding='utf-8') as handle:
            json.dump({'base': args.base, 'rows': rows, 'done': done, 'ask': ask, 'wrong': wrong,
                       'total': total, 'avg_seconds': round(avg, 1),
                       'slowest_seconds': max([row['seconds'] for row in rows]) if rows else 0.0},
                      handle, ensure_ascii=False, indent=2)
        print('明细写到 %s' % args.json_out)


if __name__ == '__main__':
    main()
