"""题目六条发车规则的端到端验证脚本（只读演示，不改动仓库代码与样例数据）。

映射关系：
- 观星回执/发车核对单  -> /api/sky/schedule 返回的 receipt / row_version / release
- 气象站预报撤回        -> remove 撤下场次；ban 为不可由回滚恢复的永久撤回
- 迟到的原始记录        -> observed_at/recorded_at 晚于请求时刻 at 的观测/信号
- 多站同时提交更正      -> 同 base 的并发发布，只有一个能推进版本（stale-base 409）
- 整张单同一版目录      -> 单次决策内所有 row_version 与 release 同版，历史版读自己的倒排
"""
import copy
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from sky_calendar.contracts import Rejected, TelescopeSessionReader  # noqa: E402
from sky_calendar.portal import TelescopeSessionDesk  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[1] / 'sample_data' / 'field_catalog.json'
PUBLIC = TelescopeSessionReader('club-leader', ('public',))


def line(title):
    print('\n' + '=' * 78 + f'\n{title}\n' + '=' * 78)


def show(receipt):
    keys = ('state', 'release', 'live_release', 'at', 'request_id', 'receipt',
            'unchanged_session_keys', 'last_rule_release', 'reasons')
    print(json.dumps({k: receipt[k] for k in keys if k in receipt}, ensure_ascii=False, indent=2))
    print('场次（observation_slot / row_version / 风险 / 预报证据）:')
    for item in receipt['items']:
        evidence = item.get('session_context', {}).get('source_observations', [])
        print(f"  - {item['observation_slot']:<14} row_version={item['row_version']} "
              f"risk={item['disruption_risk']:<5} evidence={evidence}")


def fresh_desk():
    workspace = tempfile.TemporaryDirectory()
    desk = TelescopeSessionDesk(Path(workspace.name) / 'catalog.sqlite')
    return desk, workspace


# ---------------------------------------------------------------- Act 1/2/3
line('Act 1-3：样例目录——正常回执、云量事故、停办与恢复')
desk_a, _ = fresh_desk()
sample = json.loads(SAMPLE.read_text(encoding='utf-8'))
req = sample['request']
desk_a.seed(SAMPLE)

normal = desk_a.search(req | {'request_id': 'rcpt-normal'}, PUBLIC)
print('【正常】排期按主题配额(max_family)与云量时效排序后推荐的场次：')
show(normal)
assert normal['state'] == 'observation-sequenced'

print('\n同一张已签发回执，回到原入口（同 request_id、同内容、同版本）重放：')
again = desk_a.search(req | {'request_id': 'rcpt-normal'}, PUBLIC)
print(f"  幂等返回同一张核对单：receipt 相同 = {again['receipt'] == normal['receipt']}")
assert again['receipt'] == normal['receipt']

print('\n同一 request_id 携带不同内容（想换内容重放）：')
try:
    desk_a.search(req | {'request_id': 'rcpt-normal', 'limit': 3}, PUBLIC)
except Rejected as exc:
    print(f"  -> HTTP {exc.status} {exc.code}: {exc}")
    assert exc.status == 409

incident = desk_a.session_registry.publish(sample['incident'])
print(f"\n气象事件发布 -> 目录推进到 revision {incident['revision']}，旧回执跨版本重放：")
try:
    desk_a.search(req | {'request_id': 'rcpt-normal'}, PUBLIC)
except Rejected as exc:
    print(f"  -> HTTP {exc.status} {exc.code}: {exc}（旧回执不能在新版本直接放行）")
    assert exc.status == 409

degraded = desk_a.search(req | {'request_id': 'rcpt-during'}, PUBLIC)
print('\n事故版重判（云量概率 1.0、风险 0.99 >= 阈值 0.65）：')
show(degraded)
assert degraded['state'] == 'check-cloud-cover'
assert degraded['reasons'].get('session-disruption-risk')

desk_a.session_registry.rollback({'base': 2, 'to': 1, 'operation_id': 'restore'})
recovered = desk_a.search(req | {'request_id': 'rcpt-after'}, PUBLIC)
print('\n回滚到 rev1 后重新判定：')
show(recovered)
assert recovered['state'] == 'observation-sequenced'

# ---------------------------------------------------------------- Act 4
line('Act 4：场次临时停办（remove）与永久撤回（ban）——旧回执一律不能放行')
desk_b, _ = fresh_desk()
desk_b.seed(SAMPLE)
key = 'moon-hill-a'

desk_b.session_registry.publish({'base': 1, 'operation_id': 'suspend-session', 'remove': [key]})
after_remove = desk_b.search(req | {'request_id': 'rcpt-removed'}, PUBLIC)
alive = {item['observation_slot'] for item in after_remove['items']}
print(f"remove 撤下 {key} 后，推荐场次里是否还含该场：{key in alive}（应为 False）")
assert key not in alive
snapshot = desk_b.session_registry.session_snapshot()
print(f"当前版目录中是否还查得到该行：{key in {r['id'] for r in snapshot.telescope_session_records}}（False）")

desk_b.session_registry.rollback({'base': 2, 'to': 1, 'operation_id': 'undo-remove'})
back = desk_b.session_registry.session_snapshot()
print(f"回滚后 {key} 是否随旧索引恢复：{key in {r['id'] for r in back.telescope_session_records}}（True）")
assert key in {r['id'] for r in back.telescope_session_records}

desk_b.session_registry.publish({'base': 3, 'operation_id': 'ban-session', 'ban': [key]})
desk_b.session_registry.rollback({'base': 4, 'to': 3, 'operation_id': 'try-restore-banned'})
after_ban = desk_b.session_registry.session_snapshot()
print(f"ban 永久撤回后再回滚，{key} 是否仍被排除："
      f"{key not in {r['id'] for r in after_ban.telescope_session_records}}（True，回滚救不回）")
assert key not in {r['id'] for r in after_ban.telescope_session_records}

# ---------------------------------------------------------------- Act 5
line('Act 5：迟到的原始记录不能放行 + 多站并发更正的版本一致性')
from sky_calendar.sky_decay.observations import verify_session_provenance  # noqa: E402
from sky_calendar.contracts import TelescopeSessionMatch  # noqa: E402

edition = desk_b.session_registry.session_snapshot()
from sky_calendar.celestial_terms.service import parse_session_query  # noqa: E402
from sky_calendar.contracts import NightObservingNeed  # noqa: E402
query = parse_session_query(NightObservingNeed.from_body(req, PUBLIC), edition.session_rules)
row = next(r for r in edition.telescope_session_records if r['id'] == 'crater-night')
future_signal = {'publisher': 'operations', 'recorded_at': req['at'] + 900, 'batch': 'late-batch'}
proved, reason = verify_session_provenance(
    TelescopeSessionMatch(row | {'schedule_published_signal': future_signal}, 1.0), edition, query)
print(f"带未来时间戳的补报信号 -> provenance={proved}, 拦截原因={reason}")
assert reason == 'signal-provenance-from-future'

from sky_calendar.sky_decay.observations import bind_schedule_observation  # noqa: E402
late_row = row | {'plan_telescope_updated_at': req['at'] + 60}
bound = bind_schedule_observation(TelescopeSessionMatch(late_row, 1.0), query, edition)
print(f"迟到的业务观测(plan_telescope_updated_at=at+60) -> forecast_clear_minutes="
      f"{bound.session_signals['forecast_clear_minutes']}（None=不参与放行计算）")
assert bound.session_signals['forecast_clear_minutes'] is None

from concurrent.futures import ThreadPoolExecutor  # noqa: E402
desk_c, _ = fresh_desk()
desk_c.seed(SAMPLE)


def concurrent_publish(name):
    try:
        return desk_c.session_registry.publish(
            {'base': 1, 'operation_id': name, 'settings': {'station_note': name}})['revision']
    except Rejected as exc:
        return exc.code


with ThreadPoolExecutor(max_workers=2) as pool:
    outcomes = set(pool.map(concurrent_publish, ('station-office', 'station-satellite')))
print(f"两个气象站同 base 并发提交更正 -> 结果集合 {outcomes}（一个成功 rev2，另一个 stale-base 409）")
assert outcomes == {2, 'stale-base'}

one_shot = desk_c.search(req | {'request_id': 'rcpt-one-version'}, PUBLIC)
versions = {item['row_version'] for item in one_shot['items']}
head = one_shot['release']
# 同版一致性：整张单在一次快照内读出；行版本只可能 <= 决策版本，引用未来行版本会被拒（500）
print(f"整张核对单：决策版 release={head}，各行 row_version={sorted(versions)}，"
      f"全部不超过当前版 = {all(v <= head for v in versions)}")
assert all(v <= head for v in versions)
assert one_shot['last_rule_release'] == head
# 决策只认当前链上的目录；显式钉住历史 revision 时，读到的是那一版自己的快照与倒排
pinned = desk_c.search(req | {'request_id': 'rcpt-pinned', 'revision': 1}, PUBLIC)
print(f"显式按 rev1 决策：release={pinned['release']}，行版本集合="
      f"{sorted({i['row_version'] for i in pinned['items']})}（历史版用历史倒排，TRAP-54）")
assert pinned['release'] == 1
hist = desk_c.session_registry.session_snapshot(1)
print(f"历史快照规则键数量={len(hist.session_rules)}，当前版规则键数量="
      f"{len(desk_c.session_registry.session_snapshot().session_rules)}（后者含并发胜出站的 settings）")

# ---------------------------------------------------------------- Act 6
line('Act 6：离发车几分钟，山顶补报到达——逐场判定哪些还能按原回执出发')
T = 1_800_000_000
base_rows = copy.deepcopy(sample['initial']['upsert'])


def make_row(template, idx, group, risk, live_until, *, suspended=False, no_notice=False):
    r = copy.deepcopy(template)
    r.update({
        'id': f'hill-{idx}',
        'telescope_session_group': group,
        'telescope_session_terms': ['moon viewing', 'moom viewing'],
        'telescope_session_facets': ['moon viewing', 'accessible', 'walk-up'],
        'area': 'hilltop',
        'session_state': 'open',
        'created_at': T - 12_000,
        'recorded_at': T - 600,
        'registration_opens': T - 3_600,
        'registration_closes': T + 1_800,
        'starts_at': T + 900,                      # 距发车 15 分钟
        'telescope_session_live_from': T - 7_200,
        'telescope_session_live_until': T + 10_800,
        'disruption_risk': risk,
        'seats': 30, 'enrolled': 10, 'held': 0,
        'plan_telescope_batch': f'readings-{idx}',
        'plan_telescope_updated_at': T - 300,
    })
    if no_notice:
        r.pop('disruption_notice', None)
    else:
        r['disruption_notice'] = {
            'issued_at': T - 1_200,
            'probability': risk,
            'telescope_session_live_until': live_until,
        }
    if suspended:
        r['telescope_session_restrictions'] = ['suspended']
    return r


rows = [
    make_row(base_rows[0], 1, 'alpha-series', 0.10, T + 3_600),                 # 补报有效
    make_row(base_rows[1], 2, 'beta-series', 0.20, T + 3_600),                 # 随后临时停办
    make_row(base_rows[2], 3, 'gamma-series', 0.30, T + 3_600),                # 随后预报被撤回
]
seed_bundle = {
    'base': 0, 'operation_id': 'seed-custom',
    'settings': sample['initial']['settings'] | {'minimum_notice_minutes': 0},
    'upsert': rows,
}
desk_d, _ = fresh_desk()
desk_d.session_registry.publish(seed_bundle)
request_t = {'at': T, 'limit': 6, 'query': 'moom viewing',
             'options': {'audience': 'community', 'origin': [90, 20], 'site': 'hilltop'}}
before = desk_d.search(request_t | {'request_id': 'rcpt-before-gate'}, PUBLIC)
print('补报前（三场均在 rev1 获得签发资格）：')
show(before)
assert {i['observation_slot'] for i in before['items']} == {'hill-1', 'hill-2', 'hill-3'}

# 山顶补报：hill-1 换新版观测（仍然有效）；hill-2 临时停办（保留行但挂 suspended 标记，
# 使停办原因以可对账的原因码留在回执里）；hill-3 的预报由气象站撤回
new_hill1 = copy.deepcopy(rows[0])
new_hill1.update({
    'recorded_at': T - 120,
    'plan_telescope_updated_at': T - 90,
    'plan_telescope_batch': 'readings-1-supplement',
    'disruption_notice': {'issued_at': T - 120, 'probability': 0.08,
                          'telescope_session_live_until': T + 3_600},
    'disruption_risk': 0.08,
})
suspended_hill2 = copy.deepcopy(rows[1])
suspended_hill2['telescope_session_restrictions'] = ['suspended']
desk_d.session_registry.publish({
    'base': 1, 'operation_id': 'hilltop-supplement',
    'upsert': [new_hill1, suspended_hill2],
})
# hill-3：气象站撤回预报 -> 用一行不带 disruption_notice 的更正表达“通知已撤回”
hill3_withdrawn = copy.deepcopy(rows[2])
hill3_withdrawn.pop('disruption_notice', None)
desk_d.session_registry.publish({
    'base': 2, 'operation_id': 'forecast-withdrawal',
    'upsert': [hill3_withdrawn],
})

at_gate = desk_d.search(request_t | {'request_id': 'rcpt-at-gate'}, PUBLIC)
print('\n补报/撤回全部到达后，发车前重判：')
show(at_gate)

departable = {i['observation_slot'] for i in at_gate['items']}
print('\n结论：')
print(f"  可按原回执出发的场次        : {sorted(departable)}")
print(f"  被拦下的场次及原因          : {json.dumps(at_gate['reasons'], ensure_ascii=False)}")
print(f"  旧回执重放（跨 rev3）        :", end=' ')
try:
    desk_d.search(request_t | {'request_id': 'rcpt-before-gate'}, PUBLIC)
    print('未拦截（异常）')
except Rejected as exc:
    print(f"HTTP {exc.status} {exc.code}")
    assert exc.status == 409

assert departable == {'hill-1'}
assert at_gate['reasons'].get('suspended-record') == 1
assert at_gate['reasons'].get('forecast-unavailable') == 1
hill1_item = next(i for i in at_gate['items'] if i['observation_slot'] == 'hill-1')
assert hill1_item['row_version'] == 2
assert hill1_item['session_context']['source_observations'][0]['batch'] == 'readings-1-supplement'
print(f"\n hill-1 的行在 rev3 未再变动，故列入 unchanged_session_keys={at_gate['unchanged_session_keys']}，"
      "其旧核对内容仍有效；但旧回执整体跨版本重放仍被 409 拒绝（见上）。")
print('\n全部断言通过：只有补报仍然有效的 hill-1 能走；停办的 hill-2 与预报被撤回的 hill-3 拦下。')
