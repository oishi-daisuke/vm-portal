"""PVE API のクライアント。呼び出す API は権限マトリクスにあるものに限る。"""
import ssl

import httpx


class PveError(Exception):
    """PVE との通信に失敗した。内容は利用者へ返さない。"""


def _version_tuple(version):
    try:
        return tuple(int(part) for part in str(version).split(".")[:2])
    except ValueError as error:
        raise PveError("PVE のバージョンを解釈できません") from error


def supports(version, minimum):
    return _version_tuple(version) >= _version_tuple(minimum)


class PveClient:
    def __init__(self, base_url, token_id, token_secret, ca_file=None, transport=None):
        self.base_url = base_url.rstrip("/")
        self._auth = f"PVEAPIToken={token_id}={token_secret}"
        self.ssl_context = ssl.create_default_context(cafile=ca_file) if ca_file else None
        self._http = httpx.AsyncClient(
            base_url=f"{self.base_url}/api2/json",
            headers={"Authorization": self._auth},
            timeout=15,
            follow_redirects=False,
            verify=self.ssl_context or True,
            transport=transport,
        )

    async def aclose(self):
        await self._http.aclose()

    async def _request(self, method, path, **kwargs):
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise PveError(f"{method} {path}: {type(error).__name__}") from error
        if response.status_code >= 400:
            raise PveError(f"{method} {path}: HTTP {response.status_code}")
        try:
            return response.json()["data"]
        except (ValueError, KeyError) as error:
            raise PveError(f"{method} {path}: 応答を解釈できません") from error

    async def version(self):
        return (await self._request("GET", "/version"))["version"]
