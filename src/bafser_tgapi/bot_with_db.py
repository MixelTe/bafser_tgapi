from typing import Any, Generic, TypeVar

from bafser import Log, db_session
from sqlalchemy.orm import Session

from .bot import Bot
from .db.user import TgUserBase
from .types import User

T = TypeVar("T", bound="BotWithDB[Any]", covariant=True)
TUser = TypeVar("TUser", bound=TgUserBase)


class BotWithDB(Bot, Generic[TUser]):
    _userCls: type[TUser]
    __db_sess: Session | None = None
    __user: TUser | None = None

    @property
    def db_sess(self) -> Session:
        if not self.__db_sess:
            self._create_session()
        assert self.__db_sess
        return self.__db_sess

    @property
    def user(self) -> TUser:
        if not self.__user:
            self._create_session()
        assert self.__user
        return self.__user

    def get_user(self, db_sess: Session, sender: User) -> TUser:
        user = self._userCls.get_by_id_tg(sender.id, db_sess=db_sess)
        if user is None:
            user = self._userCls.new_from_data(sender, db_sess=db_sess)
        if user.username != sender.username:
            old_username = user.username
            user.username = sender.username
            Log.updated(user, user, [("username", old_username, user.username)])
        return user

    def _create_session(self):
        assert self.sender
        self.__db_sess = db_session.create_session()
        self.__user = self.get_user(self.__db_sess, self.sender)

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any):
        if self.__db_sess:
            self.__db_sess.close()

    def __init_subclass__(cls, **kwargs: Any):
        if not hasattr(cls, "_userCls") or not cls._userCls:
            raise Exception(f"tgapi: User class is not specified: {cls.__name__}._userCls is None")
        elif not issubclass(cls._userCls, TgUserBase):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise Exception(f"tgapi: User class is not subclass of TgUserBase: {cls.__name__}._userCls")
