from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services.ws_hub import hub

router = APIRouter()


@router.websocket("/ws/{channel}")
async def ws_endpoint(websocket: WebSocket, channel: str):
    await hub.connect(channel, websocket)
    try:
        while True:
            await websocket.receive_text()  # unused, just keeps the connection alive
    except WebSocketDisconnect:
        await hub.disconnect(channel, websocket)
