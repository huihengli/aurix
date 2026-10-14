"""启动 Agent 运行时：python -m aurix_agent"""

import uvicorn

from aurix_agent.runtime.app import create_app
from aurix_common.config import RuntimeSettings
from aurix_common.log import configure_logging


def main() -> None:
    settings = RuntimeSettings()
    configure_logging(settings.log_level)
    uvicorn.run(
        create_app(settings),
        host=settings.runtime_host,
        port=settings.runtime_port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
