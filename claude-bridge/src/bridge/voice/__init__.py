"""Voice pipeline package — Pipecat/Twilio Media Streams integration.

Opt-in: only active when TWILIO_VOICE_MODE=mediastream and OPENAI_API_KEY is set.
Import guard: all pipecat imports are deferred so the bridge boots cleanly without
the voice optional-dep group installed.
"""
