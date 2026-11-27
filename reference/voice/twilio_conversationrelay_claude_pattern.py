# MIT License (original Twilio/Anthropic demo pattern — adapted pseudocode)
#
# This file is a CLEAN-ROOM PSEUDOCODE SKETCH derived from the patterns described in:
#   - https://www.twilio.com/en-us/blog/integrate-anthropic-twilio-voice-using-conversationrelay
#   - https://github.com/pkamp3/cr-anthropic-demo  (MIT, 2 stars, but canonical pattern)
#
# It is NOT a verbatim copy; it has been rewritten to show how the same ConversationRelay
# pattern would wire into Coding_loop's claude-bridge instead of calling Anthropic directly.
#
# SOURCE PATTERN: https://github.com/pkamp3/cr-anthropic-demo
# RETRIEVED: 2026-04-22
#
# KEY INSIGHT FOR Coding_loop:
#   Twilio ConversationRelay handles STT and TTS on Twilio's infrastructure.
#   Your WebSocket server receives *text* transcripts from Twilio and returns *text* replies.
#   This means the "LLM call" is just an HTTP POST — perfect for proxying through claude-bridge.
#   No audio ever touches your server. Twilio's STT converts caller speech → text,
#   your server calls the bridge, bridge calls Claude, text response flows back,
#   Twilio TTS speaks it to the caller.
#
# ARCHITECTURE:
#
#   [Caller's phone]
#        |  PSTN audio
#   [Twilio Voice]
#        |  STT (on Twilio's side)
#        |  WebSocket JSON {"type": "prompt", "voicePrompt": "user's words"}
#   [THIS SERVER — FastAPI + WebSocket]
#        |  POST http://localhost:BRIDGE_PORT/v1/complete
#   [claude-bridge on macOS host]
#        |  budget check, audit log, approval if needed
#        |  spawns claude subprocess
#   [Claude response text]
#        |  back to THIS SERVER
#        |  WebSocket JSON {"type": "text", "token": "response words"}
#   [Twilio Voice]
#        |  TTS (on Twilio's side)
#   [Caller hears AI voice]
#
# OUTBOUND CALL (agent initiates):
#   Bridge calls Twilio REST API → POST /Calls
#   Twilio dials Nathan's number, connects to same /twiml endpoint
#   Same pipeline runs in reverse for the greeting.

import asyncio
import json
import os
import httpx
from fastapi import FastAPI, WebSocket, Request
from fastapi.responses import HTMLResponse
from fastapi.websockets import WebSocketDisconnect
from twilio.twiml.voice_response import VoiceResponse, Connect

app = FastAPI()

# URL of claude-bridge /v1/complete endpoint (runs on macOS host, accessible from container)
BRIDGE_URL = os.getenv("BRIDGE_URL", "http://host.internal:8765/v1/complete")

# Optional: bearer token expected by the bridge
BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "")

SYSTEM_PROMPT = (
    "You are Nathan's personal AI assistant taking a voice call. "
    "Respond conversationally. Keep answers concise — this is a phone call. "
    "Spell out numbers and avoid markdown symbols."
)


@app.api_route("/twiml", methods=["GET", "POST"])
async def twiml_endpoint(request: Request):
    """
    Twilio calls this webhook when a call arrives (or is placed outbound).
    We respond with TwiML that tells Twilio to use ConversationRelay,
    pointing it at our WebSocket server.
    """
    host = request.url.hostname
    # Use wss:// in production; ws:// only behind ngrok/cloudflare tunnel HTTPS termination
    ws_url = f"wss://{host}/relay"

    response = VoiceResponse()
    connect = Connect()
    # ConversationRelay TwiML verb — Twilio handles all STT/TTS
    # language and voice can be customised; 'en-US' + Google Chirp sounds natural
    connect.conversation_relay(
        url=ws_url,
        language="en-US",
        tts_provider="google",
        voice="Google.en-US-Chirp3-HD-Aoede",
        transcription_provider="google",
        interruptible=True,
    )
    response.append(connect)
    return HTMLResponse(content=str(response), media_type="application/xml")


@app.websocket("/relay")
async def relay_websocket(websocket: WebSocket):
    """
    Twilio ConversationRelay WebSocket handler.

    Twilio sends JSON messages:
      {"type": "setup", ...}         — call metadata on connection
      {"type": "prompt", "voicePrompt": "...", "last": true/false}  — user speech transcript
      {"type": "interrupt", ...}     — user interrupted

    We respond with JSON:
      {"type": "text", "token": "...", "last": true/false}  — text tokens for TTS
    """
    await websocket.accept()
    conversation_history = [{"role": "system", "content": SYSTEM_PROMPT}]

    try:
        async for raw in websocket.iter_text():
            msg = json.loads(raw)
            event_type = msg.get("type")

            if event_type == "setup":
                # Call metadata arrives here — caller number, call SID, etc.
                # Good place to load Nathan-specific context from memory if needed.
                call_sid = msg.get("callSid", "unknown")
                caller = msg.get("from", "unknown")
                print(f"Call started: SID={call_sid} from={caller}")
                continue

            if event_type == "prompt":
                user_text = msg.get("voicePrompt", "").strip()
                if not user_text:
                    continue

                print(f"User said: {user_text}")
                conversation_history.append({"role": "user", "content": user_text})

                # Call the claude-bridge — this is where ALL policy/budget/audit happens.
                # The bridge is the only path to Claude. Never call Anthropic directly here.
                reply_text = await call_bridge(conversation_history)

                conversation_history.append({"role": "assistant", "content": reply_text})
                print(f"Assistant: {reply_text}")

                # Stream the text back to Twilio for TTS.
                # Twilio will start speaking as soon as it gets the first token.
                # We can chunk for lower latency, but for simplicity send whole reply.
                await websocket.send_json({
                    "type": "text",
                    "token": reply_text,
                    "last": True
                })

            elif event_type == "interrupt":
                # User interrupted. Clear any buffered TTS by sending empty last token.
                await websocket.send_json({"type": "text", "token": "", "last": True})

    except WebSocketDisconnect:
        print("Call ended / WebSocket disconnected.")


async def call_bridge(conversation_history: list[dict]) -> str:
    """
    POST to the claude-bridge /v1/complete endpoint.
    The bridge enforces budget, rate limits, audit logging, and approval gates.

    Adjust the request body shape to match your bridge's actual API contract.
    """
    headers = {"Content-Type": "application/json"}
    if BRIDGE_TOKEN:
        headers["Authorization"] = f"Bearer {BRIDGE_TOKEN}"

    payload = {
        "messages": conversation_history,
        "max_tokens": 256,   # Short for voice; can be raised for complex queries
        "model": "claude-sonnet-4-6",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(BRIDGE_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    # Adjust field path to match your bridge's response envelope
    return data.get("content", [{}])[0].get("text", "Sorry, I couldn't get a response.")


# ---------------------------------------------------------------------------
# OUTBOUND CALL HELPER
# The agent loop can call this to ring Nathan's phone proactively.
# Requires Twilio REST client and a configured outbound number.
# ---------------------------------------------------------------------------

def place_outbound_call(
    to_number: str,
    from_number: str,
    public_twiml_url: str,
    twilio_account_sid: str,
    twilio_auth_token: str,
) -> str:
    """
    Initiate an outbound call to Nathan.
    public_twiml_url must point to /twiml on a publicly reachable server
    (ngrok tunnel or Cloudflare Tunnel URL).

    Returns the Twilio Call SID.
    """
    from twilio.rest import Client
    client = Client(twilio_account_sid, twilio_auth_token)
    call = client.calls.create(
        to=to_number,
        from_=from_number,
        url=public_twiml_url,  # Twilio fetches TwiML from here when Nathan answers
    )
    return call.sid


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 5055)))
