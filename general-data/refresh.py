"""general-data 基础数据统一刷新入口（baostock 版）。

把 4 张表（leaders / daily / adjust_factor / financial）的刷新集中在一个入口：

用法:
    python refresh.py                        # 日常增量（daily+因子+近两季财报+指数+两融）
    python refresh.py --full                 # 首灌：daily 从 2020 年起，财报从 2020Q1 起
    python refresh.py --no-financial         # 跳过财报（行情快速刷新）
    python refresh.py --no-margin            # 跳过两融大盘汇总
    python refresh.py --financial-since 2022Q1  # 财报回填起点
    python refresh.py --daily-since 2026-09-15 # 日线回填起点（近1个月补缺）
    python refresh.py --limit 3              # 只处理前 N 只（调试/小样本验证）
    python refresh.py --purge                 # 清除 5 年窗口外行情并 VACUUM
    python refresh.py --stats                # 只打印各表覆盖情况，不刷新
    python refresh.py --retry-failed         # 补跑上次失败的段（CI 检测标记后调用）

写入全部幂等：daily/adjust_factor 历史行永不重写（存不复权价，除权只进因子
表）；financial 主键冲突覆盖（重述以最新为准）。重复运行"新增 0 行"即就绪。

刷新失败时写 .refresh_failed 标记（不入库）；CI 在刷新步骤后检测到标记会
等待 240s 调 --retry-failed 补跑，全部成功后自动清除标记。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date

import baostock as bs

import bsfetch
import leadersdb

FULL_START = '2020-01-01'          # daily 首灌起点
FULL_FIN_YEAR, FULL_FIN_QUARTER = 2020, 1   # 财报首灌起点
INDEX_CODE = 'sh.000001'           # 上证综指（大盘环境判定用）
RETAIN_YEARS = 5                   # 滚动保留窗口（--purge 清除窗口外行情）
MAX_CONSECUTIVE_FAIL = 5           # 连续失败达到该数视为连接已死，熔断中止本段
PRICE_SLEEP = 1.0                  # 逐股拉取间隔（秒），降低 baostock 连发压力
FAILED_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             '.refresh_failed')

_conn_dead = False                 # baostock 连接疑似中断（熔断后置位，跳过后续段）


def current_quarter(today: date) -> tuple[int, int]:
    """今天所处的报告期 (year, quarter)。"""
    return today.year, (today.month - 1) // 3 + 1


def next_quarter(y: int, q: int) -> tuple[int, int]:
    return (y + 1, 1) if q == 4 else (y, q + 1)


def refresh_leaders(conn) -> int:
    """龙头维表：CSV 全量 upsert。返回行数。"""
    n = leadersdb.import_leaders_from_csv(conn)
    print('[refresh] leaders: {} 只（CSV 同步完成）'.format(n))
    return n


def refresh_daily(conn, leaders, since=None) -> dict:
    """逐股增量拉日线：从库内 max_date+1（空则 2020-01-01）拉到今天。
    since 给定时强制回填起点（幂等补缺，已有行不重写）。
    返回 {'ok': n, 'failed': n, 'inserted': n}。"""
    global _conn_dead
    today = date.today().isoformat()
    ok = failed = inserted = skipped = 0
    consecutive = 0
    for i, it in enumerate(leaders):
        if i:
            time.sleep(PRICE_SLEEP)
        if consecutive >= MAX_CONSECUTIVE_FAIL:
            _conn_dead = True
            print('[refresh] [FATAL] 连续 {} 只查询失败，疑似 baostock 连接中断，中止 daily'.format(
                consecutive))
            break
        code = it['code']
        max_d = leadersdb.get_max_trade_date(conn, code)
        if since:
            start, mode = since, '回填'
        elif max_d:
            y, m, d = (int(x) for x in max_d.split('-'))
            start = date.fromordinal(date(y, m, d).toordinal() + 1).isoformat()
            if start > today:
                skipped += 1        # 库内已是最新交易日（当天已刷过），直接跳过
                consecutive = 0
                continue
            mode = '增量'
        else:
            start, mode = FULL_START, '首灌'
        try:
            rows = bsfetch.fetch_daily(code, it['exchange'], start, today)
            n = leadersdb.upsert_daily_rows(conn, rows)
            inserted += n
            ok += 1
            consecutive = 0
            print('  [{}] {} {}: {} 行, 新增 {}'.format(
                mode, code, it['name'], len(rows), n))
        except Exception as err:
            failed += 1
            consecutive += 1
            print('  [WARN] {} {}: {}'.format(code, it['name'], err))
    print('[refresh] daily: 成功 {} · 失败 {} · 跳过 {} · 新增 {} 行'.format(
        ok, failed, skipped, inserted))
    return {'ok': ok, 'failed': failed, 'inserted': inserted, 'skipped': skipped}


def refresh_adjust_factors(conn, leaders) -> int:
    """逐股拉全量复权因子（每股十几条，代价小），INSERT OR IGNORE。"""
    global _conn_dead
    if _conn_dead:
        print('[refresh] 连接已中断，跳过 adjust_factor')
        return 0
    inserted = 0
    consecutive = 0
    for i, it in enumerate(leaders):
        if i:
            time.sleep(PRICE_SLEEP)
        if consecutive >= MAX_CONSECUTIVE_FAIL:
            _conn_dead = True
            print('[refresh] [FATAL] 因子连续 {} 只失败，疑似连接中断，中止 adjust_factor'.format(
                consecutive))
            break
        try:
            rows = bsfetch.fetch_adjust_factor(it['code'], it['exchange'])
            inserted += leadersdb.upsert_adjust_factors(conn, rows)
            consecutive = 0
        except Exception as err:
            consecutive += 1
            print('  [WARN] 因子 {} {}: {}'.format(it['code'], it['name'], err))
    print('[refresh] adjust_factor: 新增 {} 行'.format(inserted))
    return inserted


def refresh_financial(conn, leaders, since=None, recent_quarters=2) -> dict:
    """逐股逐季拉财务，UPSERT。

    起点 = since / 库内 max_quarter 的下一季 / 近 recent_quarters 季（空库时）。
    返回 {'ok': n, 'failed': n, 'upserted': n}。
    """
    global _conn_dead
    if _conn_dead:
        print('[refresh] 连接已中断，跳过 financial')
        return {'ok': 0, 'failed': 0, 'upserted': 0}
    cy, cq = current_quarter(date.today())
    ok = failed = upserted = 0
    consecutive = 0
    for i, it in enumerate(leaders):
        if consecutive >= MAX_CONSECUTIVE_FAIL:
            _conn_dead = True
            print('[refresh] [FATAL] 财务连续 {} 季失败，疑似连接中断，中止 financial'.format(
                consecutive))
            break
        code = it['code']
        max_q = leadersdb.get_max_quarter(conn, code)
        if since:
            y, q = since
        elif max_q:
            y, q = next_quarter(*max_q)
        else:
            # 空库：近 N 季（含当前报告期，未发布则空结果跳过）
            idx = (cy - 1) * 4 + cq - recent_quarters
            y, q = (idx - 1) // 4 + 1, (idx - 1) % 4 + 1
        if max_q and (y, q) > (cy, cq):
            continue  # 已是最新
        if i:
            time.sleep(PRICE_SLEEP)
        while (y, q) <= (cy, cq):
            try:
                row = bsfetch.fetch_financial(code, it['exchange'], y, q)
                if row is not None:
                    upserted += leadersdb.upsert_financial_rows(conn, [row])
                ok += 1
                consecutive = 0
            except Exception as err:
                failed += 1
                consecutive += 1
                print('  [WARN] 财务 {} {}Q{}: {}'.format(code, y, q, err))
            y, q = next_quarter(y, q)
    print('[refresh] financial: 查询 {} 季 · 失败 {} · 新增/更新 {} 行'.format(
        ok, failed, upserted))
    return {'ok': ok, 'failed': failed, 'upserted': upserted}


def purge_old_data(conn, today: date) -> int:
    """清除滚动窗口（RETAIN_YEARS 年）外的行情数据并 VACUUM 瘦身。

    只动 daily / index_daily（有 trade_date 的大表）；财报/因子/维表量小
    且与窗口无关，不清。删除发生才 VACUUM。返回删除行数。"""
    cutoff = today.replace(year=today.year - RETAIN_YEARS).isoformat()
    deleted = 0
    for table in ('daily', 'index_daily'):
        cur = conn.execute(
            'DELETE FROM {} WHERE trade_date < ?'.format(table), (cutoff,))
        deleted += cur.rowcount
    if deleted:
        conn.commit()
        conn.execute('VACUUM')
        conn.commit()
    print('[refresh] purge: cutoff {} · 删除 {} 行{}'.format(
        cutoff, deleted, '（已 VACUUM 瘦身）' if deleted else ''))
    return deleted


def refresh_index(conn) -> int:
    """上证综指日线增量刷新：从库内 max_date+1 拉到今天，INSERT OR IGNORE。
    返回新增行数。"""
    if _conn_dead:
        print('[refresh] 连接已中断，跳过 index_daily')
        return 0
    today = date.today().isoformat()
    max_d = leadersdb.get_index_max_date(conn, INDEX_CODE)
    if max_d:
        y, m, d = (int(x) for x in max_d.split('-'))
        start = date.fromordinal(date(y, m, d).toordinal() + 1).isoformat()
        if start > today:
            print('[refresh] index {}: 已是最新 ({})'.format(INDEX_CODE, max_d))
            return 0
    else:
        start = FULL_START
    rows = bsfetch.fetch_index_daily(INDEX_CODE, start, today)
    n = leadersdb.upsert_index_daily(conn, rows)
    print('[refresh] index_daily {}: 新增 {} 行 ({}~)'.format(
        INDEX_CODE, n, start))
    return n


def refresh_margin(conn, since=None) -> int:
    """融资融券大盘汇总增量刷新（akshare 沪深两所，T+1 发布，失败仅告警）。
    akshare 未安装时静默跳过。返回新增行数。"""
    try:
        import marginfetch
    except ImportError as err:
        print('[refresh] [WARN] marginfetch 导入失败，跳过两融: {}'.format(err))
        return 0
    try:
        return marginfetch.fetch_and_store_margin(conn, since=since)
    except Exception as err:
        print('[refresh] [WARN] margin 刷新失败（不影响主流程）: {}'.format(err))
        return 0


def parse_quarter(s: str) -> tuple[int, int]:
    """'2022Q1'/'2022q1' -> (2022, 1)。"""
    s = s.strip().upper()
    year, q = s.split('Q')
    return int(year), int(q)


def show_stats(conn) -> int:
    leadersdb.show_stats(conn)
    return 0


def _read_failed_marker() -> list:
    """读失败标记（utf-8-sig 兼容手工创建的带 BOM 文件），返回段名列表。"""
    if not os.path.exists(FAILED_MARKER):
        return []
    with open(FAILED_MARKER, 'r', encoding='utf-8-sig') as f:
        return [x.strip().lstrip('\ufeff') for x in f if x.strip()]


def _mark_failed(section: str) -> None:
    """把失败段去重追加进标记文件，供 CI 补跑步骤检测。"""
    existing = _read_failed_marker()
    if section not in existing:
        existing.append(section)
    with open(FAILED_MARKER, 'w', encoding='utf-8') as f:
        f.write('\n'.join(existing) + '\n')
    print('[refresh] [MARK] {} 刷新失败，已写标记待补跑'.format(section))


def retry_failed(conn, leaders) -> int:
    """补跑上次失败的段（全部幂等增量），成功即清除，仍有失败保留标记。"""
    sections = _read_failed_marker()
    if not sections:
        print('[retry] 无失败标记，无需补跑')
        return 0
    print('[retry] 补跑失败段: {}'.format(', '.join(sections)))
    try:
        bsfetch._ensure_login()
    except Exception as err:
        print('[retry] [WARN] 补跑登录失败，保留标记: {}'.format(err))
        return 0
    remaining = []
    for sec in sections:
        try:
            if _conn_dead:
                raise RuntimeError('baostock 连接中断，终止补跑')
            if sec == 'daily':
                st = refresh_daily(conn, leaders)
                refresh_adjust_factors(conn, leaders)
                if st['failed'] >= 3:
                    raise RuntimeError('daily 仍有 {} 只失败'.format(st['failed']))
            elif sec == 'financial':
                st = refresh_financial(conn, leaders)
                if st['failed'] >= 3:
                    raise RuntimeError('financial 仍有 {} 季失败'.format(st['failed']))
            elif sec == 'index':
                refresh_index(conn)
            else:
                print('[retry] 未知段 {}，原样保留'.format(sec))
                remaining.append(sec)
                continue
            print('[retry] {} 补跑完成'.format(sec))
        except Exception as err:
            print('[retry] [WARN] {} 补跑失败: {}'.format(sec, err))
            remaining.append(sec)
    if remaining:
        with open(FAILED_MARKER, 'w', encoding='utf-8') as f:
            f.write('\n'.join(remaining) + '\n')
        print('[retry] {} 段仍失败，保留标记'.format(len(remaining)))
    else:
        os.remove(FAILED_MARKER)
        print('[retry] 全部补跑成功，标记已清除')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='general-data 基础数据统一刷新')
    parser.add_argument('--full', action='store_true',
                        help='首灌：财务从 2020Q1 起（daily 本就从 2020-01-01 起）')
    parser.add_argument('--no-financial', action='store_true',
                        help='跳过财报表（行情快速刷新）')
    parser.add_argument('--no-margin', action='store_true',
                        help='跳过融资融券大盘汇总（marginfetch）')
    parser.add_argument('--margin-since', type=str, default=None,
                        help='两融回填起点 YYYYMMDD（空表默认近 120 天）')
    parser.add_argument('--financial-since', type=str, default=None,
                        help='财报回填起点，格式 2020Q1')
    parser.add_argument('--daily-since', type=str, default=None,
                        help='日线回填起点 YYYY-MM-DD（如近1个月：从该日强制拉到今天，幂等补缺）')
    parser.add_argument('--limit', type=int, default=None,
                        help='只处理前 N 只股票（调试用）')
    parser.add_argument('--purge', action='store_true',
                        help='清除 {} 年滚动窗口外的行情数据并 VACUUM（CI 每年 5 月 1 日执行）'.format(RETAIN_YEARS))
    parser.add_argument('--stats', action='store_true',
                        help='只打印各表覆盖情况，不刷新')
    parser.add_argument('--retry-failed', action='store_true',
                        help='补跑上次刷新失败的段（CI 检测到 .refresh_failed 后调用）')
    args = parser.parse_args()

    t0 = time.time()
    conn = leadersdb.connect()
    leadersdb.init_schema(conn)

    if args.stats:
        rc = show_stats(conn)
        conn.close()
        return rc

    refresh_leaders(conn)
    all_leaders = leadersdb.get_all_leaders(conn)
    leaders = [r for r in all_leaders if r['exchange'] in ('SH', 'SZ')]
    n_skip = len(all_leaders) - len(leaders)
    if n_skip:
        print('[refresh] 跳过 {} 只非 A 股（港股/美股，baostock 不覆盖，维表已保留）'.format(n_skip))
    if args.limit:
        leaders = leaders[:args.limit]
    if not leaders:
        print('[refresh] [ERROR] 龙头维表为空，无法继续')
        return 1

    if args.retry_failed:
        rc = retry_failed(conn, leaders)
        conn.close()
        return rc

    # 初始登录带验证：登录不通就快速终止（否则 308 只逐只重试会拖满 workflow 超时）
    try:
        bsfetch._ensure_login()
    except RuntimeError as err:
        print('[refresh] [FATAL] baostock 登录失败，跳过本次全部刷新段: {}'.format(err))
        for sec in ('daily', 'financial', 'index'):
            _mark_failed(sec)
        conn.close()
        print('[refresh] 已写失败标记，等待 CI 补跑；用时 {:.1f}s'.format(time.time() - t0))
        return 0

    st_daily = refresh_daily(conn, leaders, since=args.daily_since)
    refresh_adjust_factors(conn, leaders)

    st_fin = {'ok': 0, 'failed': 0, 'upserted': 0}
    if not args.no_financial:
        since = None
        if args.financial_since:
            since = parse_quarter(args.financial_since)
        elif args.full:
            since = (FULL_FIN_YEAR, FULL_FIN_QUARTER)
        st_fin = refresh_financial(conn, leaders, since=since)

    try:
        refresh_index(conn)
    except Exception as err:
        print('[refresh] [WARN] index 刷新失败: {}'.format(err))
        _mark_failed('index')

    # —— 统一写失败标记（CI 补跑兜底；_mark_failed 自带去重） ——
    if _conn_dead:
        for sec in ('daily', 'financial', 'index'):
            _mark_failed(sec)
    else:
        if st_daily['failed'] >= 3:
            _mark_failed('daily')
        if st_fin['failed'] >= 3:
            _mark_failed('financial')

    if not args.no_margin:
        refresh_margin(conn, since=args.margin_since)

    if args.purge:
        purge_old_data(conn, date.today())

    conn.close()
    if not _conn_dead:
        bs.logout()
    print('[refresh] 完成，用时 {:.1f}s'.format(time.time() - t0))
    return 0


if __name__ == '__main__':
    sys.exit(main())
