import logging
import sys

# gunicorn 通过 wsgi:app 启动时不会走 main.py 的 setup_log(),
# 若不在此处初始化 root logger, 各模块的 logger.info/warning 会因没有 handler
# 被直接丢弃——诊断日志(如承认页 HFState 状态)就永远不会出现在 docker logs 里。
# 这里显式配置 StreamHandler 到 stdout, 保证容器日志可见; force=True 覆盖任何
# 已存在的空配置。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)

from web_app import create_app  # noqa: E402


app = create_app()
