# -*- coding: utf-8 -*-
"""test2 analysis-hub 调度入口：生成总览 → WxPusher 推送。

约定：
- WxPusher 默认推送（--no-notify 关闭；--notify 保留兼容，等价于默认行为）
- --notify-only 不重新生成总览，仅推送现有产物；推送失败仅告警，不影响主流程

用法:
  python run.py                    # 生成最新总览 + 推送
  python run.py --date 2026-10-21  # 指定日期
  python run.py --no-notify        # 生成总览但不推送
  python run.py --notify-only      # 仅推送最新总览
"""

import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import wxpusher_notify  # noqa: E402


def run_notify(report_path=None, target_date=None):
    """推送总览；优先按文件路径推送，notify-only 模式按判定基准日查找。
    未配置密钥时 wxpusher_notify 以非零码退出，仅告警。"""
    argv = ['wxpusher_notify.py']
    if report_path:
        argv.append(report_path)
    elif target_date:
        argv += ['--date', target_date]
    sys.argv = argv
    try:
        wxpusher_notify.main()
    except SystemExit as e:
        if e.code not in (0, None):
            print('[hub] WxPusher 推送未成功（告警，不影响主流程）')


def generate_overview(target=None):
    import overview
    t = target or overview._latest_date()
    if not t:
        print('[hub] [ERROR] 无工具产物，请先运行 rightside/run.py')
        return None, None
    path = overview.generate(t)
    print('[hub] 总览已生成: {}'.format(path))
    return t, path


def main(argv):
    date = None
    if '--date' in argv:
        i = argv.index('--date')
        if i + 1 < len(argv):
            date = argv[i + 1]

    notify_only = '--notify-only' in argv

    if notify_only:
        run_notify(target_date=date)
        return 0

    no_notify = '--no-notify' in argv

    target, path = generate_overview(date)
    if not target:
        return 1

    if not no_notify:
        run_notify(report_path=path)
    else:
        print('[hub] 跳过 WxPusher 推送 (--no-notify)')

    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
