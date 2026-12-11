import argparse

import uvicorn


def main():
    parser = argparse.ArgumentParser(description="蓝奏云 S3 / OBS 网关")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run("app.main:create_app", factory=True, host=args.host, port=args.port, workers=1)


if __name__ == "__main__":
    main()
