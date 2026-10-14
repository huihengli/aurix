"""启动确认执行器：python -m aurix_executor"""

import uvicorn

from aurix_common.config import ExecutorSettings
from aurix_common.log import configure_logging
from aurix_executor.app import create_app


def main() -> None:
    settings = ExecutorSettings()
    configure_logging(settings.log_level)
    uvicorn.run(
        create_app(settings),
        host=settings.executor_host,
        port=settings.executor_port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
