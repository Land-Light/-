"""Tensakit 無人採点 — 認証(Cognito SRP + メールOTP)と API クライアント。

段階1(本ファイルの現状): ログイン(リフレッシュトークン取得)・トークン保持・
  セッション確立・未提出答案の検知。
段階2(実JSONサンプル入手後に追加): 答案詳細→採点→編集バックアップ書込。

■ セキュリティ方針
- パスワードは認証の瞬間だけ使い、保存もログ出力もしない。
- id/access/refresh トークンはログに出さない。API レスポンスでも返さない
  (例外: /tensakit-login の成功画面だけは、利用者本人が環境変数に貼って永続化
   できるよう refresh token を一度だけ表示する)。
- 本保存・提出・添削完了・コメントに相当する API は呼ばない。
"""

import json
import os
import time

import requests

REGION = "ap-northeast-1"
USER_POOL_ID = os.environ.get("TENSAKIT_POOL_ID", "ap-northeast-1_yWlNTYEXx")
CLIENT_ID = os.environ.get("TENSAKIT_CLIENT_ID", "3tksracvfbuurpq7b6hf3sc5bv")
# API ベース(末尾 / 付き)。例: https://tensakit.toshin-correction.com/api/
API_BASE = os.environ.get(
    "TENSAKIT_API_BASE", "https://tensakit.toshin-correction.com/api/"
)

# リフレッシュトークンの保持先:
#  - 環境変数 TENSAKIT_REFRESH_TOKEN: Render ダッシュボードで差し替え可能・再起動でも残る(永続)。
#  - ファイル(_TOKEN_PATH): 実行中コンテナ内での最新保持。無料枠は再起動で消えるため、
#    ログイン成功画面で新しい refresh token を表示し、利用者が環境変数へ貼って永続化する。
_TOKEN_PATH = os.environ.get("TENSAKIT_TOKEN_PATH", "/tmp/tensakit_token.json")


class TensakitAuthError(RuntimeError):
    """認証に関する失敗(未ログイン・トークン失効など)。"""


# ---------------------------------------------------------------------------
# Cognito 認証(SRP + メールOTP MFA)
# ---------------------------------------------------------------------------
def _cognito_client():
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    # 認証前のためAWS署名は不要(UNSIGNED)。
    return boto3.client(
        "cognito-idp", region_name=REGION, config=Config(signature_version=UNSIGNED)
    )


def _extract_tokens(ar: dict) -> dict:
    return {
        "id_token": ar["IdToken"],
        "access_token": ar["AccessToken"],
        "refresh_token": ar.get("RefreshToken"),
        "expires_in": int(ar.get("ExpiresIn", 3600)),
        "obtained_at": int(time.time()),
    }


def begin_login(username: str, password: str) -> dict:
    """SRP 認証の1段目。

    返り値:
      - MFA 無し: {"status": "ok", "tokens": {...}}
      - MFA 有り: {"status": "mfa", "challenge_name", "session", "username"}
    """
    from pycognito.aws_srp import AWSSRP

    client = _cognito_client()
    srp = AWSSRP(
        username=username, password=password,
        pool_id=USER_POOL_ID, client_id=CLIENT_ID, client=client,
    )
    auth_params = srp.get_auth_params()
    resp = client.initiate_auth(
        ClientId=CLIENT_ID, AuthFlow="USER_SRP_AUTH", AuthParameters=auth_params,
    )
    # pycognito のバージョン差を吸収(引数1つ/2つ)。
    try:
        challenge_responses = srp.process_challenge(resp["ChallengeParameters"], auth_params)
    except TypeError:
        challenge_responses = srp.process_challenge(resp["ChallengeParameters"])
    resp = client.respond_to_auth_challenge(
        ClientId=CLIENT_ID, ChallengeName="PASSWORD_VERIFIER",
        ChallengeResponses=challenge_responses,
    )
    if "AuthenticationResult" in resp:
        return {"status": "ok", "tokens": _extract_tokens(resp["AuthenticationResult"])}
    return {
        "status": "mfa",
        "challenge_name": resp.get("ChallengeName", ""),
        "session": resp.get("Session", ""),
        "username": username,
    }


_MFA_CODE_KEY = {
    "EMAIL_OTP": "EMAIL_OTP_CODE",
    "SMS_MFA": "SMS_MFA_CODE",
    "SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE",
}


def complete_mfa(username: str, code: str, challenge_name: str, session: str) -> dict:
    """SRP 認証の2段目(メールOTP等のコードを送ってトークンを得る)。"""
    client = _cognito_client()
    code_key = _MFA_CODE_KEY.get(challenge_name, "EMAIL_OTP_CODE")
    resp = client.respond_to_auth_challenge(
        ClientId=CLIENT_ID, ChallengeName=challenge_name, Session=session,
        ChallengeResponses={"USERNAME": username, code_key: code},
    )
    if "AuthenticationResult" not in resp:
        raise TensakitAuthError(
            "MFA後に想定外のチャレンジが返りました: " + resp.get("ChallengeName", "?")
        )
    return _extract_tokens(resp["AuthenticationResult"])


def refresh_tokens(refresh_token: str) -> dict:
    """リフレッシュトークンから id/access トークンを更新(MFA 不要)。"""
    client = _cognito_client()
    resp = client.initiate_auth(
        ClientId=CLIENT_ID, AuthFlow="REFRESH_TOKEN_AUTH",
        AuthParameters={"REFRESH_TOKEN": refresh_token},
    )
    t = _extract_tokens(resp["AuthenticationResult"])
    # リフレッシュ時は新しい refresh token が返らないことが多い → 既存を引き継ぐ。
    if not t.get("refresh_token"):
        t["refresh_token"] = refresh_token
    return t


# ---------------------------------------------------------------------------
# リフレッシュトークンの保持
# ---------------------------------------------------------------------------
def save_refresh_token(refresh_token: str) -> None:
    try:
        with open(_TOKEN_PATH, "w", encoding="utf-8") as f:
            json.dump({"refresh_token": refresh_token, "saved_at": int(time.time())}, f)
    except OSError:
        pass  # 保存できなくても環境変数経由の永続化があるので致命ではない


def load_refresh_token() -> str:
    """最新のリフレッシュトークンを返す。

    優先: 実行中コンテナのファイル(直近ログイン) → 環境変数(再起動後の種)。
    どちらも無ければ空文字。
    """
    try:
        with open(_TOKEN_PATH, encoding="utf-8") as f:
            rt = json.load(f).get("refresh_token")
            if rt:
                return rt
    except (OSError, ValueError):
        pass
    return os.environ.get("TENSAKIT_REFRESH_TOKEN", "") or ""


def token_status() -> dict:
    """認証状態の目安(トークン自体は返さない)。"""
    rt = load_refresh_token()
    if not rt:
        return {"logged_in": False, "message": "未ログイン。/tensakit-login でログインしてください。"}
    # リフレッシュできるか(=有効か)を実際に試す。
    try:
        refresh_tokens(rt)
        return {"logged_in": True, "message": "リフレッシュトークン有効。"}
    except Exception as e:  # noqa: BLE001 — 失効/無効を状態として記録
        name = type(e).__name__
        return {
            "logged_in": False,
            "message": "リフレッシュトークンが失効/無効の可能性。再ログインしてください。",
            "detail": name,
        }


# ---------------------------------------------------------------------------
# Tensakit API クライアント
# ---------------------------------------------------------------------------
def get_session():
    """保存済みリフレッシュトークンから Cookie セッション付きの requests.Session を作る。

    返り値: requests.Session(Authorization: Bearer <idToken> 付き、Cookie 済み)。
    失敗時: TensakitAuthError。
    """
    rt = load_refresh_token()
    if not rt:
        raise TensakitAuthError("リフレッシュトークンがありません。/tensakit-login でログインしてください。")
    try:
        t = refresh_tokens(rt)
    except Exception as e:  # noqa: BLE001
        raise TensakitAuthError("トークン更新に失敗(失効の可能性): " + type(e).__name__) from e
    # 更新できた refresh token は保存(稀に更新される場合に備える)。
    if t.get("refresh_token") and t["refresh_token"] != rt:
        save_refresh_token(t["refresh_token"])

    sess = requests.Session()
    # 二段構成: Cognito トークンを authenticate/session に送って Cookie セッション化。
    r = sess.post(
        API_BASE + "authenticate/session",
        json={
            "token": t["id_token"],
            "accessToken": t["access_token"],
            "refreshToken": t["refresh_token"],
        },
        timeout=30,
    )
    r.raise_for_status()
    # tensaku-be/* には Authorization: Bearer <idToken> も付ける。
    sess.headers.update({"Authorization": "Bearer " + t["id_token"]})
    return sess


def _as_sheet_list(data):
    """sheets レスポンスの形ゆれ(list / {sheets:[]} / {data:[]})を吸収してリスト化。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("sheets", "data", "items", "results"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def _sheet_field(sheet: dict, *keys, default=""):
    for k in keys:
        if k in sheet and sheet[k] not in (None, ""):
            return sheet[k]
    return default


def list_ungraded(sess) -> dict:
    """未提出(status != 'submitted')の答案を検知する。

    返り値: {"total": N, "ungraded": [{"id","name","status"}...]}
    個人情報を広く返さないよう、id/name/status のみ抽出する。
    """
    r = sess.get(
        API_BASE + "tensaku-be/correction/sheets",
        params={"includeDemo": "false"}, timeout=30,
    )
    r.raise_for_status()
    sheets = _as_sheet_list(r.json())
    ungraded = []
    for s in sheets:
        if not isinstance(s, dict):
            continue
        status = _sheet_field(s, "status", default="")
        if status == "submitted":
            continue
        # 表示名: トップレベル name か examination.data.name を探す。
        name = _sheet_field(s, "name")
        if not name:
            exam = s.get("examination") or {}
            data = (exam.get("data") if isinstance(exam, dict) else {}) or {}
            name = data.get("name", "") if isinstance(data, dict) else ""
        sid = _sheet_field(s, "id", "asId", "as_id", "sheetId")
        ungraded.append({"id": sid, "name": name, "status": status})
    return {"total": len(sheets), "ungraded": ungraded}
