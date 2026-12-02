import importlib
import logging
import os
import threading
import time
import traceback
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn, ParamSpec
from urllib.parse import urlparse, urlunparse

import requests
from bafser import (
    JsonObj,
    Undefined,
    UserBase,
    get_app_config,
    override_get_current_user,
    override_get_db_session,
    response_msg,
)
from bafser.data.user import DefaultGetter as DefaultUserGetter
from bafser.utils.get_db_session import DefaultGetter as DefaultDBGetter
from flask import Flask, g, has_request_context, request
from flask import url_for as flask_url_for

import bafser_config

from .types import MessageEntity, Update

if TYPE_CHECKING:
    from .bot import Bot

bot_token = ""
bot_name = ""
webhook_token = ""
url = ""
devmode = False

flask_app: Flask | None = None
bot_cls: "type[Bot] | None" = None
webhook_route = "/webhook"
thread_local = threading.local()


def setup(botCls: type["Bot"] | None = None, app: Flask | None = None, dev: bool = False):
    """`dev = app.DEV_MODE if app else dev`"""
    global bot_token, bot_name, webhook_token, url, bot_cls, devmode, flask_app
    if app:
        flask_app = app
        dev = get_app_config().DEV_MODE
    devmode = dev
    try:
        data = read_config(bafser_config.config_dev_path if dev else bafser_config.config_path)
        bot_token = data["bot_token"]
        bot_name = data["bot_name"]
        webhook_token = data["webhook_token"]
        url = data["url"].strip("/") + "/"
    except Exception as e:
        logging.error(f"Cant read config\n{e}")
        raise e

    if bafser_config.bot_folder:

        def import_dir(path: str):
            import_module = path.replace("/", ".").replace("\\", ".")
            for file in os.listdir(path):
                fpath = os.path.join(path, file)
                if os.path.isdir(fpath):
                    if not file.startswith("__"):
                        import_dir(fpath)
                    continue
                if not file.endswith(".py"):
                    continue
                module = import_module + "." + file[:-3]
                importlib.import_module(module)

        if os.path.exists(bafser_config.bot_folder):
            import_dir(bafser_config.bot_folder)

    if botCls:
        bot_cls = botCls
        bot_cls.init()

    if app:
        app.post(webhook_route)(webhook)


@override_get_db_session
def get_db_session(getter: DefaultDBGetter):
    if has_request_context():
        return getter()
    bot = thread_local.bot if hasattr(thread_local, "bot") else None
    from . import BotWithDB

    if bot and isinstance(bot, BotWithDB):
        return bot.db_sess
    raise Exception("tgapi: cant get db session - no request or BotWithDB context")


@override_get_current_user
def get_current_user(getter: DefaultUserGetter, lazyload: bool, for_update: bool) -> UserBase | None:
    if has_request_context():
        return getter(lazyload, for_update)
    bot = thread_local.bot if hasattr(thread_local, "bot") else None
    from . import BotWithDB

    if bot and isinstance(bot, BotWithDB):
        return bot.user  # type: ignore
    raise Exception("tgapi: cant get current user - no request or BotWithDB context")


def read_config(path: str):
    data: dict[str, str] = {}
    with open(path) as f:
        for line in f:
            if "=" not in line:
                continue
            i = line.index("=")
            key, value = line[:i], line[i + 1 :]
            data[key.strip().replace(" ", "_")] = value.strip()
    return data


def check_webhook_token(token: str):
    return token == webhook_token


def get_url(path: str):
    while path.startswith("/"):
        path = path[1:]
    return url + path


def get_bot_name():
    return bot_name


def process_update(update: Update, req_id: str = ""):
    if not bot_cls:
        raise Exception("tgapi: cant process update without Bot specified in setup")
    thread_local.req_id = req_id
    try:
        with bot_cls() as bot:
            thread_local.bot = bot
            try:
                bot._process_update(update)
            except BotAnswerException as answer:
                bot.sendMessage(answer.text, entities=answer.entities)
    except Exception as e:
        print(e)
        logging.error("%s\n%s\n%s", e, update.json(), traceback.format_exc(), extra={"req_id": req_id})
        if devmode:
            raise e
    thread_local.bot = None


def run_long_polling():
    from .methods import getUpdates

    print("listening for updates...")
    update_id = -1
    while True:
        ok, updates = getUpdates(update_id + 1, 60)
        if not ok:
            print("Error!", updates)
            break
        for update in updates:
            update_id = max(update_id, update.update_id)
            fields = ", ".join(k for k, v in update.items() if Undefined.default(v) and k != "update_id")
            print(f"Update(update_id={update.update_id}, {fields})")
            process_update(update)


def webhook():
    token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not check_webhook_token(token):
        return response_msg("wrong token", 403)

    values, is_json = g.json
    if not is_json:
        return response_msg("body is not json", 415)

    logging.info(f"webhook: {values}")
    update = Update.new(values).valid()
    threading.Thread(target=process_update, args=(update, g.get("req_id", ""))).start()
    return "ok"


def call(method: str, data: JsonObj | dict[str, Any] | None = None, timeout: int | None = None, retries: int = 6) -> tuple[bool, Any]:
    if timeout is not None and timeout <= 0:
        timeout = None
    json = None
    if isinstance(data, dict):
        json = __item_to_json__(data)
    elif data:
        json = data.json()
    log_extra = {"req_id": thread_local.req_id} if hasattr(thread_local, "req_id") else None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(f"https://api.telegram.org/bot{bot_token}/{method}", json=json, timeout=timeout)
            if resp.ok:
                res = resp.json()
                logging.info(f"tgapi: {method}\t{json} -> {res}", extra=log_extra)
                return True, res
            if attempt >= retries or resp.status_code in (400, 409):
                logging.error(f"tgapi: {method} [{resp.status_code}]\t{json}; {resp.content}", extra=log_extra)
                return False, resp.json()
            backoff = 0.5 * (2**attempt)
            if resp.status_code == 429:
                try:
                    resp_data = resp.json()
                    retry_after = resp_data.get("parameters", {}).get("retry_after", 5)
                    backoff = max(backoff, retry_after)
                except Exception:
                    pass
            logging.warning(
                f"tgapi retry {attempt + 1}/{retries}: {method} [{resp.status_code}], sleeping {backoff:.2f}s",
                extra=log_extra,
            )
            time.sleep(backoff)
        except Exception as e:
            err = f"{e}".replace(bot_token, "[bot_token]")
            if attempt >= retries:
                logging.error(f"tgapi call error\n{err}", extra=log_extra)
                raise Exception("tgapi call error") from e
            backoff = 0.5 * (2**attempt)
            logging.warning(f"tgapi retry {attempt + 1}/{retries}: {method} {err}, sleeping {backoff:.2f}s", extra=log_extra)
            time.sleep(backoff)
    return False, None


P = ParamSpec("P")


def call_async(fn: Callable[P, Any], *args: P.args, **kwargs: P.kwargs):
    def _call(fn: Callable[P, Any], req_id: Any, *args: P.args, **kwargs: P.kwargs):
        if req_id:
            thread_local.req_id = req_id
        fn(*args, **kwargs)

    req_id = thread_local.req_id if hasattr(thread_local, "req_id") else None
    threading.Thread(target=_call, args=(fn, req_id, *args), kwargs=kwargs).start()


def call_async_daemon(fn: Callable[P, Any], *args: P.args, **kwargs: P.kwargs):
    def _call(fn: Callable[P, Any], req_id: Any, *args: P.args, **kwargs: P.kwargs):
        if req_id:
            thread_local.req_id = req_id
        fn(*args, **kwargs)

    req_id = thread_local.req_id if hasattr(thread_local, "req_id") else None
    threading.Thread(target=_call, args=(fn, req_id, *args), kwargs=kwargs, daemon=True).start()


def __item_to_json__(item: Any) -> Any:
    if isinstance(item, dict):
        r = {}
        for field, v in item.items():  # pyright: ignore[reportUnknownVariableType]
            v = __item_to_json__(v)
            if v is not None:
                r[field] = v
        return r  # pyright: ignore[reportUnknownVariableType]
    if isinstance(item, (list, tuple)):
        return [__item_to_json__(v) for v in item if v is not None]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(item, JsonObj):
        return item.json()
    return item


def set_webhook(allowed_updates: list[str] | None = None):
    from .methods import setWebhook

    ok, r = setWebhook(get_url(webhook_route), webhook_token, allowed_updates)
    if not ok:
        raise Exception(f"tgapi: cant set webhook\n{r}")
    return r


def configure_webhook(set: bool, allowed_updates: list[str] | None = None):
    global bot_token, bot_name, webhook_token, url
    from .methods import deleteWebhook, setWebhook

    if set:
        ok, r = setWebhook(get_url(webhook_route), webhook_token, allowed_updates)
    else:
        ok, r = deleteWebhook(True)

    print(f"{ok}\n {r}")


def url_for(endpoint: str, *, _anchor: str | None = None, _scheme: str | None = None, _double_slash: bool = False, **values: Any):
    if not flask_app:
        raise Exception("tgapi: no application")
    with flask_app.app_context(), flask_app.test_request_context():
        new_url = flask_url_for(endpoint, _anchor=_anchor, _scheme=_scheme, **values)
    parsed = list(urlparse(new_url))
    parsed_host = list(urlparse(url))
    parsed[0] = parsed_host[0]
    parsed[1] = parsed_host[1]
    if _double_slash:
        parsed[2] = parsed[2].replace("/", "//")
    return urlunparse(parsed)


class BotAnswerException(Exception):
    def __init__(self, text: str, entities: list[MessageEntity] | None):
        self.text = text
        self.entities = entities
        super().__init__(text, entities)


def raiseBotAnswer(text: str, entities: list[MessageEntity] | None = None) -> NoReturn:
    raise BotAnswerException(text, entities)
