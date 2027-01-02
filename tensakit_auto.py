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


# ---------------------------------------------------------------------------
# 段階2準備: サンプル取得(構造だけ返す・個人情報/本文は伏せる)
# ---------------------------------------------------------------------------
import re as _re  # noqa: E402

_UUID_RE = _re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                       r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_B64_RE = _re.compile(r"^[A-Za-z0-9+/=\r\n]+$")
# 個人情報とみなすキー(小文字比較)。exam_title の "name" は構造に必要なので除外。
_PII_KEYS = {
    "email", "mail", "mailaddress", "emailaddress", "tel", "phone", "phonenumber",
    "電話", "電話番号", "氏名", "studentname", "username", "user_name", "studentnumber",
    "student_number", "生徒番号", "address", "住所", "birthday", "birthdate", "生年月日",
    "school", "志望校", "lastname", "firstname", "familyname", "givenname",
    "kana", "furigana", "ふりがな", "せいと",
}
# 自由記述(本文は返さず型・文字数だけ)。採点基準の label/description 等は保持する。
_COMMENT_KEYS = {"comment", "comments", "freetext", "free_text", "feedback",
                 "memo", "note", "notes", "講評", "コメント", "総評"}


def _meta_str(v):
    """文字列を『型・文字数』だけに伏せる。"""
    s = v if isinstance(v, str) else str(v)
    return {"__redacted__": "text", "type": type(v).__name__, "len": len(s)}


def _meta_b64(v):
    s = v if isinstance(v, str) else str(v)
    return {"__redacted__": "base64", "len": len(s), "prefix": s[:8]}


def _looks_b64(v) -> bool:
    return isinstance(v, str) and len(v) > 400 and bool(_B64_RE.match(v.strip()))


# 値が「IDの参照リスト」になっているキー(小文字)。要素を一貫置換する。
_ID_LIST_KEYS = {"additions", "deductions", "studentchoiceids", "choices",
                 "additionids", "deductionids", "choiceids"}


def _make_redactor():
    """sheet 詳細とバックアップで共有する伏せ字化器(collect→apply の2段)。

    まず両ドキュメントから『既知のID(文字列)』を収集して ID_n を割り当て、
    次に両ドキュメントで、値・辞書キーを問わずその文字列を一貫して ID_n に置換する。
    これにより sheet のツリー上のID と backup の参照(リスト要素・辞書キー)が対応する。
    返り値: (collect(node), apply(node,path)->node, redacted_paths, idmap)
    ※ ビット衝突(配点など小さな整数とIDの取り違え)を避けるため、置換対象は文字列のみ。
    """
    idmap: dict = {}
    redacted: list = []

    def reg(v):
        if isinstance(v, str) and v and v not in idmap:
            idmap[v] = f"ID_{len(idmap) + 1}"

    def collect(node):
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if _UUID_RE.match(str(k)):
                    reg(k)  # 辞書キー自体がID(例: correctionsEntity が criterionId でキー化)
                if kl.endswith("id") and isinstance(v, str):
                    reg(v)
                elif (kl.endswith("ids") or kl in _ID_LIST_KEYS) and isinstance(v, list):
                    for x in v:
                        reg(x)
                elif isinstance(v, str) and _UUID_RE.match(v):
                    reg(v)
                collect(v)
        elif isinstance(node, list):
            for x in node:
                collect(x)
        elif isinstance(node, str) and _UUID_RE.match(node):
            reg(node)

    def apply(node, path=""):
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                kl = str(k).lower()
                p = f"{path}.{k}" if path else k
                nk = idmap.get(str(k), k)  # キーがIDなら置換
                if kl in _PII_KEYS:
                    out[nk] = "<redacted:pii>"; redacted.append((p, "PII"))
                elif kl in _COMMENT_KEYS:
                    out[nk] = _meta_str(v); redacted.append((p, "free-text"))
                elif kl == "file" or _looks_b64(v):
                    out[nk] = _meta_b64(v); redacted.append((p, "base64/pdf"))
                else:
                    out[nk] = apply(v, p)
            return out
        if isinstance(node, list):
            return [apply(x, path + "[]") for x in node]
        if isinstance(node, str):
            return idmap.get(node, node)
        return node

    return collect, apply, redacted, idmap



def _summarize(node, path="", out=None, depth=0):
    """構造サマリー: JSONパス・型・配列長を一覧化(配列は先頭要素のみ展開)。"""
    if out is None:
        out = []
    if depth > 40:
        return out
    if isinstance(node, dict):
        if path:
            out.append(f"{path}: object({len(node)} keys)")
        for k, v in node.items():
            _summarize(v, f"{path}.{k}" if path else k, out, depth + 1)
    elif isinstance(node, list):
        out.append(f"{path}: array(len={len(node)})")
        if node:
            _summarize(node[0], path + "[0]", out, depth + 1)
    else:
        t = type(node).__name__
        if isinstance(node, str):
            out.append(f"{path}: str (len={len(node)})")
        else:
            out.append(f"{path}: {t} = {node!r}"[:160])
    return out


def get_sheet(sess, sid):
    r = sess.get(API_BASE + f"tensaku-be/correction/sheets/{sid}", timeout=30)
    r.raise_for_status()
    return r.json()


def get_edit_backup(sess, as_id):
    """編集バックアップ JSON を取得(署名付き download URL 経由)。無ければ None。"""
    r = sess.get(API_BASE + "tensaku-be/edit_backups/urls",
                 params={"as_id": as_id}, timeout=30)
    if r.status_code != 200:
        return None
    urls = r.json() if r.content else {}
    dl = None
    if isinstance(urls, dict):
        for k in ("download", "downloadUrl", "download_url", "get", "getUrl"):
            if isinstance(urls.get(k), str):
                dl = urls[k]; break
        if not dl:
            for v in urls.values():
                if isinstance(v, str) and v.startswith("http"):
                    dl = v; break
    if not dl:
        return None
    rr = requests.get(dl, timeout=30)
    if rr.status_code != 200 or not rr.content:
        return None
    try:
        return rr.json()
    except ValueError:
        return None


def _backup_has_corrections(backup) -> bool:
    try:
        ce = backup["v1"]["correctionsEntity"]
    except (KeyError, TypeError):
        ce = backup if isinstance(backup, dict) else {}
    s = json.dumps(ce, ensure_ascii=False)
    # 何らかの採点が入っていそうか(ざっくり)
    return any(key in s for key in ("additions", "deductions", "studentChoiceIds")) \
        and any(ch.isdigit() for ch in s)


def build_sample(sess) -> dict:
    """未提出1件の sheet 詳細と、採点済み1件の編集バックアップを取得し、
    個人情報・PDF本文・自由記述を伏せて構造だけ返す。ID は両者で一貫置換。"""
    collect, apply, redacted_paths, idmap = _make_redactor()
    result = {"note": "個人情報・PDF本文・自由記述は伏せ字化済み。IDは両ドキュメントで一貫置換。"}

    r = sess.get(API_BASE + "tensaku-be/correction/sheets",
                 params={"includeDemo": "false"}, timeout=30)
    r.raise_for_status()
    sheets = _as_sheet_list(r.json())

    ungraded = [s for s in sheets if isinstance(s, dict)
                and _sheet_field(s, "status") != "submitted"]
    graded = [s for s in sheets if isinstance(s, dict)
              and _sheet_field(s, "status") == "submitted"]

    # --- まず両方の生データを取得(ID収集を両ドキュメント横断で行うため) ---
    sheet_raw = None
    if ungraded:
        sid = _sheet_field(ungraded[0], "id", "asId", "as_id", "sheetId")
        try:
            sheet_raw = get_sheet(sess, sid)
        except Exception as e:  # noqa: BLE001
            result["sheet_detail_error"] = type(e).__name__ + ": " + str(e)[:200]
    else:
        result["sheet_detail_error"] = "未提出の答案が見つかりません。"

    backup_raw = None
    for s in graded[:8]:
        gid = _sheet_field(s, "id", "asId", "as_id", "sheetId")
        try:
            bk = get_edit_backup(sess, gid)
        except Exception:  # noqa: BLE001
            bk = None
        if bk and _backup_has_corrections(bk):
            backup_raw = bk; break
        if bk and backup_raw is None:
            backup_raw = bk  # 採点入りが無ければ空でも1件は見せる
    if backup_raw is None and "sheet_detail_error" not in result:
        result.setdefault("edit_backup_error", "編集バックアップを取得できませんでした。")
    elif backup_raw is None:
        result.setdefault("edit_backup_error", "編集バックアップを取得できませんでした。")

    # --- ID を両ドキュメントから収集 → 両方に一貫適用 ---
    if sheet_raw is not None:
        collect(sheet_raw)
    if backup_raw is not None:
        collect(backup_raw)
    if sheet_raw is not None:
        result["sheet_detail"] = apply(sheet_raw)
        result["sheet_detail_summary"] = _summarize(result["sheet_detail"])
    if backup_raw is not None:
        result["edit_backup"] = apply(backup_raw)
        result["edit_backup_summary"] = _summarize(result["edit_backup"])

    # 伏せ字化で消した項目の一覧(パスと理由)
    seen = set(); rp = []
    for p, why in redacted_paths:
        key = (p.split("[")[0], why)
        if key not in seen:
            seen.add(key); rp.append({"path": p, "reason": why})
    result["redacted"] = rp[:200]
    result["id_placeholders"] = len(idmap)
    return result
