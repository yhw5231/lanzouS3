"""Set OBS_ACCESS_KEY_ID / OBS_SECRET_ACCESS_KEY, then run this script."""
import os

import httpx

from obs import ObsClient

endpoint = os.getenv("OBS_ENDPOINT", "http://localhost:8000")
bucket = os.getenv("OBS_BUCKET", "lanzou")
client = ObsClient(access_key_id=os.environ["OBS_ACCESS_KEY_ID"],
                   secret_access_key=os.environ["OBS_SECRET_ACCESS_KEY"], server=endpoint,
                   path_style=True, signature="obs", is_secure=endpoint.startswith("https://"))


def checked(result):
    if result.status >= 300:
        raise RuntimeError(f"OBS {result.status}: {result.errorCode}: {result.errorMessage}")
    return result


try:
    checked(client.createBucket(bucket))
    checked(client.putContent(bucket, "example/obs.txt", content="来自 OBS SDK".encode()))
    listing = checked(client.listObjects(bucket))
    for item in listing.body.contents:
        print(item.key, item.size)
    print("预签名直链跳转地址（分卷对象需清单下载）:", client.createSignedUrl("GET", bucket, "example/obs.txt", expires=3600).signedUrl)
    signed = client.createSignedUrl("GET", bucket, "example/obs.txt", expires=3600, queryParams={"direct": ""})
    response = httpx.get(signed.signedUrl, headers=dict(signed.actualSignedRequestHeaders or {}))
    response.raise_for_status()
    info = response.json()
    print("蓝奏云直链 / 分卷信息:", info)
    print(f'python -m app.downloader "{info["manifest_url"]}" -o "obs.txt"')
finally:
    client.close()
