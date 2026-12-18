import argparse
import asyncio
import getpass
import sys

from xiaogpt.config_store import ConfigStore, ConfigError, redact_text
from xiaogpt.config import Config
from xiaogpt.web.auth import PasswordError, hash_password, validate_password_strength
from xiaogpt.web.server import (
    prepare_auth,
    print_temp_password_hint,
    resolve_web_settings,
    start_web_server,
)
from xiaogpt.web.state import RuntimeState
from xiaogpt.xiaogpt import MiGPT


def _get_version() -> str:
    try:
        from importlib.metadata import version

        return version("xiaogpt")
    except Exception:
        return "dev"


def _set_web_password(store: ConfigStore) -> int:
    try:
        first = getpass.getpass("请输入新的 Web 管理员密码（至少 8 位）: ")
        second = getpass.getpass("请再次输入确认: ")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if first != second:
        print("两次输入的密码不一致", file=sys.stderr)
        return 1
    try:
        validate_password_strength(first)
    except PasswordError as exc:
        print(f"密码不符合要求：{exc}", file=sys.stderr)
        return 1
    try:
        raw = store.load_raw()
    except ConfigError as exc:
        print(f"读取配置失败：{exc}", file=sys.stderr)
        return 1
    web = raw.get("web")
    if not isinstance(web, dict):
        web = {}
        raw["web"] = web
    web["password_hash"] = hash_password(first)
    web.setdefault("enabled", True)
    web.setdefault("host", "127.0.0.1")
    web.setdefault("port", 9528)
    try:
        store.save_raw(raw)
    except Exception as exc:
        print(f"保存配置失败：{exc}", file=sys.stderr)
        return 1
    print(f"Web 管理员密码已设置并保存到 {store.config_path}（只保存 scrypt 哈希）")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--hardware",
        dest="hardware",
        help="小爱 hardware",
    )
    parser.add_argument(
        "--account",
        dest="account",
        help="xiaomi account",
    )
    parser.add_argument(
        "--password",
        dest="password",
        help="xiaomi password",
    )
    parser.add_argument(
        "--model",
        dest="model",
        help="LLM model in the form of `provider:model`, e.g. openai:gpt-4o-mini",
    )
    parser.add_argument(
        "--api_key",
        "--openai_key",
        dest="api_key",
        help="API key of the model provider",
    )
    parser.add_argument(
        "--proxy",
        dest="proxy",
        help="http proxy url like http://localhost:8080",
    )
    parser.add_argument(
        "--cookie",
        dest="cookie",
        help="xiaomi cookie",
    )
    parser.add_argument(
        "--stream",
        dest="stream",
        action="store_true",
        default=None,
        help="GPT stream mode",
    )
    parser.add_argument(
        "--use_command",
        dest="use_command",
        action="store_true",
        default=None,
        help="use command to tts",
    )
    parser.add_argument(
        "--mute_xiaoai",
        dest="mute_xiaoai",
        action="store_true",
        default=None,
        help="try to mute xiaoai answer",
    )
    parser.add_argument(
        "--volc_access_key", dest="volc_access_key", help="Volcengine access key"
    )
    parser.add_argument(
        "--volc_secret_key", dest="volc_secret_key", help="Volcengine secret key"
    )
    # for fish tts
    parser.add_argument("--fish_api_key", dest="fish_api_key", help="fish api key")
    parser.add_argument(
        "--fish_voice_key", dest="fish_voice_key", help="fish voice key"
    )
    parser.add_argument(
        "--verbose",
        "-v",
        dest="verbose",
        action="count",
        default=0,
        help="show info",
    )
    parser.add_argument(
        "--tts",
        help="TTS provider",
        choices=["mi", "edge", "openai", "azure", "google", "baidu", "volc", "fish"],
    )
    parser.add_argument(
        "--config",
        dest="config",
        help="config file path",
    )
    parser.add_argument(
        "--api_base",
        dest="api_base",
        help="specify base url other than the provider's default API address",
    )
    parser.add_argument(
        "--api_format",
        dest="api_format",
        help='chat API format, e.g. "chat" for OpenAI-compatible services',
    )
    parser.add_argument(
        "--web-host",
        dest="web_host",
        help="Web management center listen address (default 127.0.0.1)",
    )
    parser.add_argument(
        "--web-port",
        dest="web_port",
        type=int,
        help="Web management center listen port (default 9528)",
    )
    parser.add_argument(
        "--no-web",
        dest="web_disabled",
        action="store_true",
        default=False,
        help="disable the Web management center for this run",
    )
    parser.add_argument(
        "--set-web-password",
        dest="set_web_password",
        action="store_true",
        help="interactively set the Web admin password and exit",
    )

    options = parser.parse_args()

    try:
        store = ConfigStore(options.config) if options.config else ConfigStore()
    except Exception as exc:
        print(f"初始化配置存储失败：{exc}", file=sys.stderr)
        return

    try:
        if store.migrate_legacy_secrets():
            print("检测到旧版明文敏感配置，已自动迁移到加密存储 secrets.yaml")
    except ConfigError as exc:
        print(f"迁移旧配置失败：{exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"初始化密钥失败：{exc}", file=sys.stderr)
        sys.exit(1)

    if options.set_web_password:
        sys.exit(_set_web_password(store))

    try:
        # Build precedence: YAML config < CLI options; web CLI options applied below.
        config = store.build_config(options)
    except ConfigError as exc:
        print(f"配置无效：{exc}", file=sys.stderr)
        sys.exit(1)

    web = dict(config.web or {})
    web.setdefault("enabled", True)
    if options.web_host:
        web["host"] = options.web_host
    if options.web_port:
        web["port"] = options.web_port
    if options.web_disabled:
        web["enabled"] = False
    config.web = web

    async def run(config: Config) -> None:
        miboy = MiGPT(config, cipher=store.cipher)
        runtime = RuntimeState(miboy, store, version=_get_version())
        runner = None
        if web.get("enabled", True):
            try:
                host, port = resolve_web_settings(
                    runtime, options.web_host, options.web_port
                )
            except ValueError as exc:
                print(f"[xiaogpt] Web 管理服务启动失败：{exc}", file=sys.stderr)
                host = None
            if host is not None:
                auth, temp_password, error = prepare_auth(runtime, host)
                if error:
                    print(f"[xiaogpt] Web 管理服务未启动：{error}", file=sys.stderr)
                elif auth is not None:
                    try:
                        runner = await start_web_server(runtime, host, port, auth)
                        print(f"[xiaogpt] Web 管理中心已启动：http://{host}:{port}/")
                        if auth.password_is_temporary:
                            print(
                                "[xiaogpt] 当前为临时密码模式，登录后请尽快修改固定密码。"
                            )
                        if temp_password:
                            print_temp_password_hint(temp_password)
                    except Exception as exc:
                        print(
                            f"[xiaogpt] Web 管理服务监听 {host}:{port} 失败：{exc}",
                            file=sys.stderr,
                        )
        else:
            print("[xiaogpt] Web 管理服务已禁用（web.enabled=false 或 --no-web）")

        # Web 管理中心是独立入口：小米账号/设备连不上时不要退出，退避重试即可，
        # 这样用户可以在网页里补账号、改设备或手动重连。
        keep_alive = bool(web.get("enabled", True)) and runner is not None
        delay = 30
        try:
            while True:
                try:
                    await miboy.run_forever()
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    message = redact_text(f"{type(exc).__name__}: {exc}")
                    miboy.record_error(message)
                    print(f"[xiaogpt] 连接小米服务失败：{message}", file=sys.stderr)
                    if not keep_alive:
                        raise
                    print(
                        f"[xiaogpt] Web 管理中心继续运行，{delay} 秒后自动重试；"
                        "请在网页「系统与安全」中检查账号与设备配置",
                        file=sys.stderr,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 300)
                    continue
        finally:
            if runner is not None:
                try:
                    await runner.cleanup()
                except Exception:
                    pass
            await miboy.close()

    asyncio.run(run(config))


if __name__ == "__main__":
    main()
