"""YouTube upload through the free YouTube Data API v3 (OAuth of the user's own account)."""
import asyncio
import json
import threading
from pathlib import Path

from canaldark.publish.base import AuthExpired, PublishResult, RetryLater, load_secret, save_secret

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CHUNK = 8 * 1024 * 1024
CATEGORY_GAMING, CATEGORY_NEWS = "20", "25"
NO_ANGLES = str.maketrans({"<": "‹", ">": "›"})  # the API refuses < and > in the title and the description
PRIVACY = {"private": "privado", "unlisted": "não listado"}


def authorize(account: str, client_secret: Path) -> None:
    """Opens Google's consent screen in the browser and stores the token in the keyring. A consent that fails (the
    user cancels, Google refuses) becomes a RuntimeError with a Portuguese message for the terminal."""
    from google.auth.exceptions import GoogleAuthError
    from google_auth_oauthlib.flow import InstalledAppFlow
    from oauthlib.oauth2.rfc6749.errors import AccessDeniedError, OAuth2Error

    try:
        creds = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES).run_local_server(port=0)
    except AccessDeniedError as e:  # "Cancelar" on the consent screen
        raise RuntimeError("a autorização foi cancelada na tela do Google: rode o comando de novo e clique em "
                           "Continuar") from e
    except OAuth2Error as e:
        raise RuntimeError(f"o Google recusou a autorização: {e.description or e.error}") from e
    except GoogleAuthError as e:
        raise RuntimeError(f"o Google recusou a autorização: {e}") from e
    except Warning as e:  # oauthlib raises it when Google grants other scopes: the YouTube box was left unticked
        raise RuntimeError("o Google não deu a permissão de enviar vídeos ao YouTube: rode o comando de novo e deixe "
                           "a permissão do YouTube marcada na tela do Google") from e
    save_secret("youtube", account, json.loads(creds.to_json()))


class UploadAbandoned(RuntimeError):
    """The caller gave up the upload (a stop past its grace): the thread stopped before sending the rest."""


def _privacy_reason(privacy: str | None) -> str | None:
    """Why the video is not public, when YouTube kept it private or unlisted (projects without the API audit)."""
    if privacy in (None, "public"):
        return None
    return (f"o YouTube deixou o vídeo como {PRIVACY.get(privacy, privacy)}: projetos do Google Cloud não "
            "verificados só publicam vídeos privados até passar na auditoria da API (veja docs/contas.md)")


class YouTubeUploader:
    def __init__(self, account: str, category: str = CATEGORY_NEWS):
        self.account = account
        self.category = category

    def _service(self):
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_authorized_user_info(load_secret("youtube", self.account), SCOPES)
        if not creds.valid:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise AuthExpired(f"token do YouTube ({self.account}) expirou: {e}") from e
            save_secret("youtube", self.account, json.loads(creds.to_json()))
        return build("youtube", "v3", credentials=creds, cache_discovery=False)

    def _upload_sync(self, video: Path, body: dict, report, stop: threading.Event | None = None) -> PublishResult:
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload

        try:
            request = self._service().videos().insert(
                part="snippet,status", body=body,
                media_body=MediaFileUpload(str(video), mimetype="video/mp4", chunksize=CHUNK, resumable=True))
            response = None
            while response is None:
                # cancelling the task does not stop a thread: without this check the last chunk would still go up,
                # and the Short would go live with nobody left to record it
                if stop is not None and stop.is_set():
                    raise UploadAbandoned(f"envio ao YouTube ({self.account}) interrompido antes do fim")
                status, response = request.next_chunk()
                if status:
                    report(status.progress() * 99)
        except HttpError as e:
            reason = str(e)
            if e.resp.status == 401:
                raise AuthExpired(f"YouTube recusou o token ({self.account}): {reason}") from e
            if e.resp.status in (403, 429) and ("quota" in reason.lower() or "rateLimit" in reason):
                raise RetryLater(f"cota do YouTube esgotada por hoje: {reason}") from e
            raise
        vid = response["id"]
        return PublishResult(id_externo=vid, url=f"https://youtube.com/shorts/{vid}",
                             motivo=_privacy_reason((response.get("status") or {}).get("privacyStatus")))

    async def upload(self, video, title, description, tags, on_progress, synthetic=False, *,
                     on_sent=None) -> PublishResult:
        loop = asyncio.get_running_loop()
        body = {
            "snippet": {"title": title.translate(NO_ANGLES)[:100],
                        "description": description.translate(NO_ANGLES)[:5000],
                        "tags": [t.lstrip("#") for t in tags][:15], "categoryId": self.category,
                        "defaultLanguage": "pt-BR"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": synthetic},
        }

        def report(p: float) -> None:
            asyncio.run_coroutine_threadsafe(on_progress(p), loop)

        stop = threading.Event()
        try:
            result = await asyncio.to_thread(self._upload_sync, video, body, report, stop)
        except asyncio.CancelledError:
            stop.set()  # the thread stops before its next chunk
            raise
        if on_sent is not None:  # the insert answered with the id: the Short exists
            await on_sent(result)
        await on_progress(100)
        return result
