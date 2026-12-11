"""Set AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, then run this script."""
import json
import os

import boto3
import httpx
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config

endpoint = os.getenv("S3_ENDPOINT", "http://localhost:8000").rstrip("/")
bucket = os.getenv("S3_BUCKET", "lanzou")
session = boto3.Session()
client = session.client("s3", endpoint_url=endpoint, config=Config(
    region_name="us-east-1", signature_version="s3v4", s3={"addressing_style": "path"},
    request_checksum_calculation="when_required", response_checksum_validation="when_required"))
try:
    client.create_bucket(Bucket=bucket)
    client.put_object(Bucket=bucket, Key="example/hello.txt", Body="你好，蓝奏云！".encode(), ContentType="text/plain; charset=utf-8")
    print(json.dumps(client.list_objects_v2(Bucket=bucket), ensure_ascii=False, default=str, indent=2))
    print("预签名直链跳转地址（分卷对象需清单下载）:", client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": "example/hello.txt"}, ExpiresIn=3600))
    request = AWSRequest(method="GET", url=f"{endpoint}/{bucket}/example/hello.txt?direct")
    S3SigV4Auth(session.get_credentials().get_frozen_credentials(), "s3", "us-east-1").add_auth(request)
    response = httpx.get(request.url, headers=dict(request.headers))
    response.raise_for_status()
    info = response.json()
    print("蓝奏云直链 / 分卷信息:", info)
    print("客户端下载并校验合并（文件流不经过网关）:")
    print(f'python -m app.downloader "{info["manifest_url"]}" -o "hello.txt"')
finally:
    client.close()
