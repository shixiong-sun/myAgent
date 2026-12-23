"""最小复现：CPython logging.config.fileConfig(disable_existing_loggers=False) 对已 disabled logger 的影响。"""
import logging
from logging.config import fileConfig

for flag in (True, False):
    lg = logging.getLogger(f"repro.disabled.{flag}")
    lg.disabled = True
    keep = logging.getLogger(f"repro.enabled.{flag}")
    keep.disabled = False
    fileConfig("/Users/sunchangpeng/myAgent-pr21/alembic.ini", disable_existing_loggers=flag)
    print(f"disable_existing_loggers={flag}: pre_disabled->{lg.disabled} pre_enabled->{keep.disabled} root_handlers={[type(h).__name__ for h in logging.getLogger().handlers]} root_level={logging.getLogger().level}")
