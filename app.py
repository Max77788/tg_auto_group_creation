import os
import asyncio
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Depends, Path
from pydantic import BaseModel, Field
from telethon import TelegramClient, functions, types
from telethon.sessions import StringSession
from telethon.errors import (
    FloodWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserPrivacyRestrictedError,
    UserAlreadyParticipantError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    UserNotMutualContactError,
)
from contextlib import asynccontextmanager

from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())

import os, time, uuid, logging, traceback
from contextvars import ContextVar
from fastapi import Request
from fastapi.responses import JSONResponse

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
SAFE_DEBUG = os.getenv("SAFE_DEBUG", "0") == "1"  # if 1, include trace in HTTP error

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
logger = logging.getLogger("tg-group-automator")

# Request ID context
_request_id: ContextVar[str] = ContextVar("_request_id", default="-")

def _ctx():
    return {"rid": _request_id.get()}


# ======== Config ========
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
STRING = os.environ["TELETHON_STRING_SESSION"]    # prefer StringSession for PaaS
BOT_USERNAME = os.environ.get("BOT_USERNAME", None)    # like @YourBot (optional)

# Optional: super simple bearer auth stub – replace with real auth (JWT/WebApp initData)
API_KEY = os.getenv("API_KEY", "dev-secret")
def require_key(x_api_key: str = Depends(lambda: os.environ.get("API_KEY", "dev-secret"))):
    # This is a placeholder: put your real auth/ACL here or use FastAPI security deps
    return True

app = FastAPI(title="TG Group Automator")
client = TelegramClient(StringSession(STRING), API_ID, API_HASH)

@app.middleware("http")
async def request_context(request: Request, call_next):
    rid = request.headers.get("x-request-id", str(uuid.uuid4()))
    _request_id.set(rid)
    start = time.time()
    try:
        response = await call_next(request)
    except Exception as e:
        # Catch unhandled exceptions to log with rid and return JSON
        trace = traceback.format_exc()
        logger.error("unhandled_exception", extra=None)
        logger.error(f"unhandled_exception rid={rid} err={type(e).__name__}: {e}\n{trace}")
        payload = {"detail": f"Internal error: {type(e).__name__}"}
        if SAFE_DEBUG:
            payload["trace"] = trace
        response = JSONResponse(status_code=500, content=payload)
    dur_ms = int((time.time() - start) * 1000)
    logger.info(f"http {request.method} {request.url.path} {response.status_code} {dur_ms}ms rid={rid}")
    response.headers["x-request-id"] = rid
    return response

@asynccontextmanager
async def lifespan(app: FastAPI):
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("StringSession not authorized (login locally to regenerate).")

# ======== Schemas ========
class CreateGroupReq(BaseModel):
    title: str = Field(..., min_length=3, max_length=128)
    about: Optional[str] = Field(default="Created by automation", max_length=255)
    add_bot: bool = True  # add BOT_USERNAME if provided

class CreateGroupRes(BaseModel):
    chat_id: int
    invite_link: str

class InviteUsersReq(BaseModel):
    chat_id: int
    usernames: List[str] = Field(..., min_items=1, description="List like ['@alice', 'bob']")

class InviteUsersRes(BaseModel):
    invited: List[str]
    failed: List[dict]  # {username, reason}

class InviteLinkRes(BaseModel):
    chat_id: int
    invite_link: str

# ======== Helpers ========

async def ensure_connected():
    if not client.is_connected():
        await client.connect()
    # optional: light ping
    # await client.get_me()

async def _ensure_megagroup(chat_id: int) -> types.TypeInputPeer:
    try:
        entity = await client.get_entity(chat_id)
        # Works with channels (supergroups) and basic groups; we prefer supergroup
        return entity
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Chat not found: {e}")

async def _export_invite_link(entity) -> str:
    # Always generate a fresh permanent invite link
    r = await client(functions.messages.ExportChatInviteRequest(peer=entity))
    # The returned object is ChatInviteExported with .link
    return r.link

# ======== Endpoints ========
@app.get("/")
async def index():
    return {"message": "Heyyo"}


@app.post("/create-group", response_model=CreateGroupRes)
async def create_group(payload: CreateGroupReq, _=Depends(require_key)):
    await ensure_connected()
    
    logger.info(f"create_group.start rid={_ctx()['rid']} title={payload.title!r} add_bot={payload.add_bot}")
    try:
        r = await client(functions.channels.CreateChannelRequest(
            title=payload.title,
            about=payload.about or "",
            megagroup=True
        ))
        chat = r.chats[0]
        logger.debug(f"create_group.result rid={_ctx()['rid']} chat_id={chat.id} title={getattr(chat,'title',None)!r}")

        if payload.add_bot and BOT_USERNAME:
            try:
                await client(functions.channels.InviteToChannelRequest(
                    channel=chat, users=[BOT_USERNAME]
                ))
                logger.info(f"create_group.bot_added rid={_ctx()['rid']} bot={BOT_USERNAME} chat_id={chat.id}")
            except (FloodWaitError, ChatAdminRequiredError, ChatWriteForbiddenError) as e:
                logger.warning(f"create_group.bot_add_failed rid={_ctx()['rid']} bot={BOT_USERNAME} chat_id={chat.id} err={type(e).__name__}: {e}")

        link = await _export_invite_link(chat)
        logger.info(f"create_group.done rid={_ctx()['rid']} chat_id={chat.id}")
        return CreateGroupRes(chat_id=chat.id, invite_link=link)

    except FloodWaitError as e:
        logger.warning(f"create_group.flood_wait rid={_ctx()['rid']} seconds={e.seconds}")
        raise HTTPException(status_code=429, detail=f"Flood wait: retry in {e.seconds}s")
    except Exception as e:
        trace = traceback.format_exc()
        logger.error(f"create_group.error rid={_ctx()['rid']} err={type(e).__name__}: {e}\n{trace}")
        detail = f"Create failed: {type(e).__name__}: {e}"
        if SAFE_DEBUG:
            detail += f"\n{trace}"
        raise HTTPException(status_code=500, detail=detail)


@app.post("/invite-users", response_model=InviteUsersRes)
async def invite_users(payload: InviteUsersReq, _=Depends(require_key)):
    entity = await _ensure_megagroup(payload.chat_id)

    invited, failed = [], []
    # Normalize usernames (strip spaces, enforce @ optional)
    normalized = [u.strip() if u.strip().startswith("@") else f"@{u.strip()}" for u in payload.usernames]

    for uname in normalized:
        try:
            user = await client.get_entity(uname)  # resolves username to user entity
            await client(functions.channels.InviteToChannelRequest(channel=entity, users=[user]))
            invited.append(uname)
        except UserAlreadyParticipantError:
            invited.append(uname)  # treat as success
        except (UsernameInvalidError, UsernameNotOccupiedError):
            failed.append({"username": uname, "reason": "invalid_or_not_found"})
        except UserPrivacyRestrictedError:
            failed.append({"username": uname, "reason": "privacy_restricted"})
        except FloodWaitError as e:
            failed.append({"username": uname, "reason": f"flood_wait_{e.seconds}s"})
        except UserNotMutualContactError:
            # Rare for channels, more for basic groups; still report
            failed.append({"username": uname, "reason": "not_mutual_contact"})
        except ChatAdminRequiredError:
            failed.append({"username": uname, "reason": "bot_or_account_lacks_admin_rights"})
        except Exception as e:
            failed.append({"username": uname, "reason": f"other:{type(e).__name__}"})

        # Gentle pacing to reduce spam flags (tune for scale)
        await asyncio.sleep(0.3)

    return InviteUsersRes(invited=invited, failed=failed)

@app.get("/invite-link/{chat_id}", response_model=InviteLinkRes)
async def get_invite_link(chat_id: int = Path(..., description="Target chat_id"), _=Depends(require_key)):
    try:
        entity = await _ensure_megagroup(chat_id)
        link = await _export_invite_link(entity)
        
        return InviteLinkRes(chat_id=chat_id, invite_link=link)
    except FloodWaitError as e:
        raise HTTPException(status_code=429, detail=f"Flood wait: retry in {e.seconds}s")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Invite link error: {e}")
