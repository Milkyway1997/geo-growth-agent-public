"""环境自检（不打印任何密钥值）。用法：doctor.py [--login]
检查：数据库连通与迁移版本、模型 Key 是否已配置、Chromium、登录目录位置、预算与目标配置、端口；
--login 会打开浏览器检查千问登录状态。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from geo.envfile import load_env

load_env()  # 在任意目录运行都能读到仓库根的 .env
ok = True


def line(flag: bool | None, msg: str) -> None:
    global ok
    ok &= flag is not False
    print({True: "✓", False: "✗", None: "·"}[flag], msg)


def main() -> None:
    from sqlalchemy import text

    from geo.storage.db import engine

    try:
        with engine().connect() as c:
            v = c.execute(text("select version_num from alembic_version")).scalar()
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            cfg = Config(str(ROOT / "backend" / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
            expected = ScriptDirectory.from_config(cfg).get_current_head()
        except Exception as e:  # noqa: BLE001 不要静默回退写死版本
            line(False, f"无法读取 Alembic head：{type(e).__name__}")
            expected = None
        if expected is None:
            return
        line(
            v == expected,
            f"数据库连通，迁移版本 {v}（期望 {expected}；不符请运行 alembic upgrade head）",
        )
    except Exception as e:  # noqa: BLE001
        line(False, f"数据库不可用（{type(e).__name__}），请在本机核对连接设置与服务状态")
    from geo.model_gateway.gateway import load_config
    cfg = load_config()
    provider = cfg["providers"][cfg["routes"]["writing"]["provider"]]
    for k in (provider["api_key_env"], provider.get("model_env")):
        if k:
            line(bool(os.environ.get(k)), f"{k} {'已设置' if os.environ.get(k) else '未设置'}")
    cp, ch = os.environ.get("GEO_CHROMIUM_PATH"), os.environ.get("GEO_BROWSER_CHANNEL")
    if cp:
        line(Path(cp).is_file() and os.access(cp, os.X_OK), "已指定 Chromium，检查可执行文件权限")
    elif ch:
        line(None, "已选择系统浏览器，尚未检查安装和沙箱支持")
    else:
        line(None, "浏览器：Playwright 自带 Chromium（需 playwright install chromium）")
    try:
        from geo.platforms import pacing

        st = pacing._load()
        cool = [k for k, v in st.items() if float(v.get("cooldown_until") or 0) > __import__("time").time()]
        line(None if cool else True, "提问节奏：" + (f"冷却中 {', '.join(cool)}" if cool else "无账号冷却"))
    except Exception:  # noqa: BLE001
        pass
    from geo.runners.browser import PROFILES_DIR

    shared = str(PROFILES_DIR).startswith(str(ROOT))
    line(None if not shared else None, f"登录目录：{PROFILES_DIR}" + ("（在项目目录内；若沙箱与 Mac 共用同一份项目目录会互相锁定，建议设 GEO_PROFILES_DIR）" if shared else ""))
    for f in ("models.yaml", "budget.yaml", "targets.yaml", "channels.yaml"):
        line((ROOT / "config" / f).exists(), f"config/{f}")
    import yaml

    t = yaml.safe_load((ROOT / "config/targets.yaml").read_text("utf-8"))["targets"]
    for k, v in t.items():
        print(f"· 目标 {k}: {v['environment']} production_write_enabled={v['production_write_enabled']}")
    b = yaml.safe_load((ROOT / "config/budget.yaml").read_text("utf-8"))
    print(f"· 预算：{b.get('daily_tokens')} token/日，{b.get('daily_cny')} 元/日")
    if "--login" in sys.argv:
        from geo.platforms.qwen_web.skill import _STATE_JS, URL
        from geo.runners.browser import BrowserSession

        try:
            s = BrowserSession("qwen")
        except Exception as e:  # noqa: BLE001 一个 profile 同时只能一个浏览器（4.4）
            line(
                False,
                f"无法启动浏览器（{type(e).__name__}），千问登录状态未知。"
                "请核对 Chromium 安装、沙箱支持、目录权限及配置目录是否被占用。"
                "已有会话时请在工作台「任务与接管」查看。",
            )
        else:
            try:
                import time

                s.goto(URL)
                time.sleep(4)
                st = s.call(lambda p: p.evaluate(_STATE_JS))
                line(
                    not st["loggedOut"],
                    "千问登录状态："
                    + ("已登录" if not st["loggedOut"] else "未登录（用工作台“任务与接管”扫码）"),
                )
            finally:
                s.close()
    print("\n结论：" + ("可以开始" if ok else "有 ✗ 项需要先处理"))


main()
