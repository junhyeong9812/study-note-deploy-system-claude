"""python -m runner — 환경 변수로 설정을 만들고 0.0.0.0:15200 에 띄운다."""
import os

from runner.config import RunnerConfig
from runner.server import SERVER_NAME, create_server

PORT = 15200


def main():
    server = create_server(("0.0.0.0", PORT), RunnerConfig.from_environment(os.environ))
    print(f"-:{SERVER_NAME}:startup listening port={PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
