"""Chat UI server with file upload support (PDF/Word/Excel)."""
import os
import re
import io
import json
import email.parser
import email.policy
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler

AGENT_URL = os.environ.get("AGENT_ENDPOINT_URL", "http://localhost:8080")
UI_PORT = int(os.environ.get("UI_PORT", "3000"))
MAX_FILE_SIZE = 200 * 1024 * 1024  # 200 MB

# session_id -> {"filename": str, "chunks": [str]}
document_store: dict = {}


def _parse_multipart(body: bytes, content_type: str) -> dict:
    """Parse multipart/form-data without the removed cgi module."""
    msg_bytes = f"Content-Type: {content_type}\r\n\r\n".encode() + body
    msg = email.parser.BytesParser(policy=email.policy.compat32).parsebytes(msg_bytes)
    fields: dict = {}
    for part in msg.walk():
        cd = part.get("Content-Disposition", "")
        if "form-data" not in cd:
            continue
        params: dict = {}
        for segment in cd.split(";"):
            segment = segment.strip()
            if "=" in segment:
                k, _, v = segment.partition("=")
                params[k.strip()] = v.strip().strip('"')
        name = params.get("name", "")
        filename = params.get("filename", None)
        data = part.get_payload(decode=True) or b""
        if name:
            fields[name] = {"data": data, "filename": filename}
    return fields


# ── Document parsing ──────────────────────────────────────────────────────────

def extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    pages = []
    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ""
        if text.strip():
            pages.append(f"[Trang {i + 1}]\n{text}")
    return "\n\n".join(pages)


def extract_docx(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = []
    for para in doc.paragraphs:
        if para.text.strip():
            parts.append(para.text)
    # Also extract tables
    for table in doc.tables:
        rows = []
        for row in table.rows:
            rows.append(" | ".join(cell.text.strip() for cell in row.cells))
        if rows:
            parts.append("\n".join(rows))
    return "\n\n".join(parts)


def extract_excel(data: bytes) -> str:
    import pandas as pd
    xl = pd.ExcelFile(io.BytesIO(data))
    parts = []
    for sheet_name in xl.sheet_names:
        df = xl.parse(sheet_name)
        df = df.dropna(how="all").fillna("")
        if not df.empty:
            parts.append(f"[Sheet: {sheet_name}]\n{df.to_string(index=False)}")
    return "\n\n".join(parts)


def extract_text(filename: str, data: bytes) -> str:
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        return extract_pdf(data)
    if ext == "docx":
        return extract_docx(data)
    if ext in ("xlsx", "xls"):
        return extract_excel(data)
    raise ValueError(f"Định dạng '{ext}' không được hỗ trợ. Dùng PDF, DOCX, XLSX hoặc XLS.")


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> list[str]:
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
            # Prefer to break at sentence boundary
            for sep in (".\n", ".\t", ". ", "\n\n", "\n"):
                pos = text.rfind(sep, start + chunk_size // 2, end)
                if pos != -1:
                    end = pos + len(sep)
                    break
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = end - overlap
        if start >= len(text):
            break
    return chunks


def search_chunks(chunks: list[str], query: str, top_k: int = 6) -> list[str]:
    if not chunks:
        return []
    query_words = set(re.findall(r"\w+", query.lower()))
    if not query_words:
        return chunks[:top_k]
    scored = []
    for chunk in chunks:
        chunk_words = set(re.findall(r"\w+", chunk.lower()))
        score = len(query_words & chunk_words)
        scored.append((score, chunk))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = [c for s, c in scored[:top_k] if s > 0]
    return top if top else chunks[:top_k]


# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BD Supporters</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; background: #f6f7fb; height: 100vh; display: flex; overflow: hidden; color: #1f2d3d; }

  /* ── Sidebar ── */
  .sidebar { width: 220px; background: #1a2332; display: flex; flex-direction: column; flex-shrink: 0; }
  .sidebar-logo { padding: 16px 16px 14px; border-bottom: 1px solid rgba(255,255,255,0.07); display: flex; align-items: center; gap: 9px; }
  .logo-mark { width: 28px; height: 28px; background: #005AFF; border-radius: 7px; display: flex; align-items: center; justify-content: center; font-size: 0.68rem; font-weight: 700; color: #fff; flex-shrink: 0; letter-spacing: 0.02em; }
  .logo-text { color: #fff; font-size: 0.88rem; font-weight: 700; line-height: 1.2; }
  .logo-text small { display: block; color: rgba(255,255,255,0.38); font-size: 0.65rem; font-weight: 400; letter-spacing: 0.02em; }
  .sidebar-nav { padding: 10px 8px; flex: 1; overflow-y: auto; }
  .nav-section-label { font-size: 0.62rem; color: rgba(255,255,255,0.28); text-transform: uppercase; letter-spacing: 0.09em; padding: 10px 10px 4px; }
  .nav-item { display: flex; align-items: center; gap: 9px; padding: 7px 10px; border-radius: 6px; color: rgba(255,255,255,0.58); font-size: 0.8rem; cursor: pointer; transition: all 0.15s; margin-bottom: 1px; }
  .nav-item svg { width: 15px; height: 15px; flex-shrink: 0; opacity: 0.75; }
  .nav-item:hover { background: rgba(255,255,255,0.07); color: rgba(255,255,255,0.9); }
  .nav-item.active { background: rgba(0,90,255,0.28); color: #fff; }
  .nav-item.active svg { opacity: 1; }
  .nav-badge { margin-left: auto; background: #005AFF; color: #fff; font-size: 0.6rem; font-weight: 700; padding: 1px 6px; border-radius: 10px; }
  .sidebar-footer { padding: 10px 12px; border-top: 1px solid rgba(255,255,255,0.07); }
  .user-row { display: flex; align-items: center; gap: 8px; }
  .user-avatar { width: 28px; height: 28px; border-radius: 50%; background: #005AFF; display: flex; align-items: center; justify-content: center; font-size: 0.62rem; font-weight: 700; color: #fff; flex-shrink: 0; }
  .user-info { flex: 1; min-width: 0; }
  .user-info .name { color: rgba(255,255,255,0.78); font-size: 0.76rem; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .user-info .role { color: rgba(255,255,255,0.32); font-size: 0.64rem; }
  .online-dot { width: 7px; height: 7px; border-radius: 50%; background: #00c875; flex-shrink: 0; }

  /* ── Main ── */
  .main { flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width: 0; }

  /* Top bar */
  .topbar { height: 50px; background: #fff; border-bottom: 1px solid #e6e9ef; padding: 0 20px; display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
  .topbar-breadcrumb { flex: 1; display: flex; align-items: center; gap: 6px; font-size: 0.82rem; color: #8f9bb3; }
  .topbar-breadcrumb .crumb-active { color: #1f2d3d; font-weight: 600; }
  .topbar-breadcrumb svg { width: 13px; height: 13px; color: #c5cee0; }
  .topbar-actions { display: flex; align-items: center; gap: 8px; }
  .status-pill { display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; background: #e6faf2; color: #0f6e56; border-radius: 20px; font-size: 0.72rem; font-weight: 500; }
  .status-pill-dot { width: 6px; height: 6px; border-radius: 50%; background: #00c875; }
  .btn-new { padding: 6px 14px; background: #005AFF; color: #fff; border: none; border-radius: 6px; font-size: 0.77rem; font-weight: 600; cursor: pointer; transition: background 0.15s; white-space: nowrap; }
  .btn-new:hover { background: #003DB3; }
  .btn-icon { width: 32px; height: 32px; border: 1px solid #e6e9ef; border-radius: 6px; background: #fff; display: flex; align-items: center; justify-content: center; cursor: pointer; transition: background 0.15s; }
  .btn-icon:hover { background: #f6f7fb; }
  .btn-icon svg { width: 15px; height: 15px; color: #8f9bb3; }

  /* Info bar */
  .infobar { background: #fff; border-bottom: 1px solid #e6e9ef; padding: 7px 20px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .infobar-label { font-size: 0.71rem; color: #8f9bb3; }
  .tag { display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; border-radius: 20px; font-size: 0.71rem; font-weight: 500; }
  .tag-session { background: #eff3fe; color: #1a56db; border: 1px solid #c8d8fc; }
  .tag-doc { background: #edfaf4; color: #0f6e56; border: 1px solid #9fe1cb; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tag-remove { cursor: pointer; opacity: 0.55; margin-left: 2px; line-height: 1; }
  .tag-remove:hover { opacity: 1; }
  .btn-new-session { padding: 3px 10px; background: transparent; color: #666; border: 1px solid #dde2eb; border-radius: 20px; cursor: pointer; font-size: 0.71rem; transition: all 0.15s; }
  .btn-new-session:hover { background: #f6f7fb; border-color: #c5cee0; }

  /* Upload */
  .upload-wrap { padding: 10px 20px 0; flex-shrink: 0; }
  .upload-zone { padding: 9px 16px; border: 1.5px dashed #c5cee0; border-radius: 8px; text-align: center; cursor: pointer; font-size: 0.78rem; color: #8f9bb3; transition: all 0.18s; background: #fafbfd; }
  .upload-zone:hover, .upload-zone.dragover { border-color: #005AFF; background: #f0f5ff; color: #005AFF; }
  .upload-zone input { display: none; }
  .upload-progress { font-size: 0.71rem; color: #005AFF; padding: 5px 0 0 2px; display: none; }

  /* Messages */
  .chat-messages { flex: 1; overflow-y: auto; padding: 16px 20px; display: flex; flex-direction: column; gap: 4px; background: #f6f7fb; }
  .msg-group { display: flex; gap: 10px; align-items: flex-start; margin-bottom: 10px; }
  .msg-group.user-group { flex-direction: row-reverse; }
  .msg-av { width: 30px; height: 30px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 0.6rem; font-weight: 700; flex-shrink: 0; margin-top: 18px; }
  .msg-av.bot { background: #eff3fe; color: #005AFF; border: 1px solid #c8d8fc; }
  .msg-av.user { background: #005AFF; color: #fff; }
  .msg-body { max-width: 74%; display: flex; flex-direction: column; gap: 3px; }
  .msg-group.user-group .msg-body { align-items: flex-end; }
  .msg-sender { font-size: 0.68rem; color: #8f9bb3; font-weight: 500; padding: 0 4px; }
  .msg-card { padding: 10px 14px; border-radius: 10px; font-size: 0.83rem; line-height: 1.58; white-space: pre-wrap; }
  .msg-card.bot { background: #fff; color: #1f2d3d; border: 1px solid #e6e9ef; border-bottom-left-radius: 3px; }
  .msg-card.user { background: #005AFF; color: #fff; border-bottom-right-radius: 3px; }
  .msg-card.doc-mode { background: #edfaf4; border: 1px solid #9fe1cb; border-left: 3px solid #00c875; border-bottom-left-radius: 3px; }
  .msg-card.thinking { opacity: 0.5; font-style: italic; background: #fff; border: 1px solid #e6e9ef; }
  .mode-tag { font-size: 0.67rem; color: #0f6e56; font-weight: 600; margin-bottom: 5px; display: block; }

  /* Suggestions */
  .suggestions { padding: 8px 20px 10px; display: flex; gap: 6px; flex-wrap: wrap; flex-shrink: 0; background: #f6f7fb; }
  .suggestion-btn { padding: 5px 13px; background: #fff; color: #1f2d3d; border: 1px solid #dde2eb; border-radius: 20px; cursor: pointer; font-size: 0.74rem; transition: all 0.15s; }
  .suggestion-btn:hover { background: #eff3fe; color: #005AFF; border-color: #c8d8fc; }

  /* Input */
  .input-area { background: #fff; border-top: 1px solid #e6e9ef; padding: 12px 20px; display: flex; gap: 10px; align-items: flex-end; flex-shrink: 0; }
  .input-area textarea { flex: 1; padding: 9px 13px; border: 1px solid #dde2eb; border-radius: 8px; resize: none; font-size: 0.83rem; font-family: inherit; outline: none; transition: border 0.18s; color: #1f2d3d; background: #f6f7fb; line-height: 1.5; }
  .input-area textarea:focus { border-color: #005AFF; background: #fff; box-shadow: 0 0 0 3px rgba(0,90,255,0.08); }
  .input-area textarea::placeholder { color: #b0bac9; }
  .send-btn { padding: 9px 20px; background: #005AFF; color: #fff; border: none; border-radius: 8px; cursor: pointer; font-size: 0.83rem; font-weight: 600; transition: background 0.15s; white-space: nowrap; display: flex; align-items: center; gap: 6px; }
  .send-btn:hover { background: #003DB3; }
  .send-btn:disabled { background: #c5cee0; cursor: not-allowed; }
  .send-btn svg { width: 14px; height: 14px; }
</style>
</head>
<body>

<!-- Sidebar -->
<div class="sidebar">
  <div class="sidebar-logo">
    <div class="logo-mark">ZP</div>
    <div class="logo-text">
      Zalopay
      <small>BD Supporters</small>
    </div>
  </div>
  <div class="sidebar-nav">
    <div class="nav-section-label">Workspace</div>
    <div class="nav-item active">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 12h.01M12 12h.01M16 12h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z"/></svg>
      AI Chat
      <span class="nav-badge">Live</span>
    </div>
    <div class="nav-item">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-6l-2-2H5a2 2 0 00-2 2z"/></svg>
      Documents
    </div>
    <div class="nav-section-label">Analytics</div>
    <div class="nav-item">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 19v-6a2 2 0 00-2-2H5a2 2 0 00-2 2v6a2 2 0 002 2h2a2 2 0 002-2zm0 0V9a2 2 0 012-2h2a2 2 0 012 2v10m-6 0a2 2 0 002 2h2a2 2 0 002-2m0 0V5a2 2 0 012-2h2a2 2 0 012 2v14a2 2 0 01-2 2h-2a2 2 0 01-2-2z"/></svg>
      Reports
    </div>
    <div class="nav-item">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z"/><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/></svg>
      Settings
    </div>
  </div>
  <div class="sidebar-footer">
    <div class="user-row">
      <div class="user-avatar">FnB</div>
      <div class="user-info">
        <div class="name">BD Supporters</div>
        <div class="role">AI Agent</div>
      </div>
      <div class="online-dot"></div>
    </div>
  </div>
</div>

<!-- Main -->
<div class="main">
  <div class="topbar">
    <div class="topbar-breadcrumb">
      <span>Zalopay</span>
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
      <span>BD Supporters</span>
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
      <span class="crumb-active">AI Market Advisor</span>
    </div>
    <div class="topbar-actions">
      <div class="status-pill">
        <span class="status-pill-dot"></span>
        Agent online
      </div>
      <button class="btn-new" onclick="newSession()">+ New session</button>
    </div>
  </div>

  <div class="infobar">
    <span class="infobar-label">Session:</span>
    <span class="tag tag-session" id="sessionLabel"></span>
    <button class="btn-new-session" onclick="newSession()">New session</button>
    <span id="docBadge" style="display:none" class="tag tag-doc">
      📄 <span id="docName"></span>
      <span class="tag-remove" onclick="removeDocument()" title="Remove document">✕</span>
    </span>
  </div>

  <div class="upload-wrap">
    <div class="upload-zone" id="uploadZone" onclick="document.getElementById('fileInput').click()"
         ondragover="onDragOver(event)" ondragleave="onDragLeave(event)" ondrop="onDrop(event)">
      <input type="file" id="fileInput" accept=".pdf,.docx,.xlsx,.xls" onchange="uploadFile(this.files[0])">
      📎 Kéo thả hoặc nhấn để tải lên PDF / Word / Excel — tối đa 200MB
    </div>
    <div class="upload-progress" id="uploadProgress">⏳ Đang xử lý tài liệu...</div>
  </div>

  <div class="chat-messages" id="messages">
    <div class="msg-group">
      <div class="msg-av bot">ZP</div>
      <div class="msg-body">
        <div class="msg-sender">BD Supporters</div>
        <div class="msg-card bot">Xin chào! Tôi là chuyên gia tư vấn F&amp;B Việt Nam. Bạn có thể hỏi về thị trường, hoặc tải lên tài liệu để tôi phân tích theo nguồn của bạn. 🍵</div>
      </div>
    </div>
  </div>

  <div class="suggestions" id="suggestions">
    <button class="suggestion-btn" onclick="sendSuggestion(this)">Quy mô thị trường F&amp;B 2024</button>
    <button class="suggestion-btn" onclick="sendSuggestion(this)">Xu hướng chuỗi cà phê</button>
    <button class="suggestion-btn" onclick="sendSuggestion(this)">Top thương hiệu fastfood</button>
    <button class="suggestion-btn" onclick="sendSuggestion(this)">Cơ hội đầu tư F&amp;B</button>
  </div>

  <div class="input-area">
    <textarea id="input" rows="2" placeholder="Nhập câu hỏi về thị trường F&B..." onkeydown="handleKey(event)"></textarea>
    <button class="send-btn" id="sendBtn" onclick="sendMessage()">
      Gửi
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 19l9 2-9-18-9 18 9-2zm0 0v-8"/></svg>
    </button>
  </div>
</div>

<script>
  let userId = localStorage.getItem('fnb_user_id');
  if (!userId) {
    userId = 'user-' + Math.random().toString(36).substr(2, 9);
    localStorage.setItem('fnb_user_id', userId);
  }

  let sessionId = sessionStorage.getItem('fnb_session_id') || newSessionId();
  let currentDoc = null; // {filename, chunkCount}

  function newSessionId() {
    const sid = 'sess-' + Math.random().toString(36).substr(2, 9) + '-' + Date.now();
    sessionStorage.setItem('fnb_session_id', sid);
    return sid;
  }

  function newSession() {
    if (currentDoc) removeDocumentFromServer();
    sessionId = newSessionId();
    currentDoc = null;
    updateDocBadge();
    updateSuggestions(false);
    document.getElementById('messages').innerHTML =
      '<div class="msg-group"><div class="msg-av bot">ZP</div><div class="msg-body"><div class="msg-sender">BD Supporters</div><div class="msg-card bot">Phiên mới bắt đầu! Tôi vẫn nhớ thông tin từ các cuộc trò chuyện trước. 🍵</div></div></div>';
    updateSessionLabel();
  }

  function updateSessionLabel() {
    document.getElementById('sessionLabel').textContent = sessionId.split('-').slice(0, 2).join('-');
  }
  updateSessionLabel();

  function updateDocBadge() {
    const badge = document.getElementById('docBadge');
    if (currentDoc) {
      document.getElementById('docName').textContent = currentDoc.filename;
      badge.style.display = 'inline-flex';
    } else {
      badge.style.display = 'none';
    }
  }

  function updateSuggestions(hasDoc) {
    const el = document.getElementById('suggestions');
    if (hasDoc) {
      el.innerHTML = `
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Tóm tắt nội dung tài liệu</button>
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Các điểm chính trong tài liệu</button>
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Số liệu quan trọng trong tài liệu</button>`;
    } else {
      el.innerHTML = `
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Quy mô thị trường F&amp;B 2024</button>
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Xu hướng chuỗi cà phê</button>
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Top thương hiệu fastfood</button>
        <button class="suggestion-btn" onclick="sendSuggestion(this)">Cơ hội đầu tư F&amp;B</button>`;
    }
  }

  // ── File upload ──────────────────────────────────────────────────────────

  function onDragOver(e) { e.preventDefault(); document.getElementById('uploadZone').classList.add('dragover'); }
  function onDragLeave(e) { document.getElementById('uploadZone').classList.remove('dragover'); }
  function onDrop(e) {
    e.preventDefault();
    document.getElementById('uploadZone').classList.remove('dragover');
    const file = e.dataTransfer.files[0];
    if (file) uploadFile(file);
  }

  async function uploadFile(file) {
    if (!file) return;
    if (file.size > 200 * 1024 * 1024) {
      appendMessage('Tệp quá lớn. Tối đa 200MB.', 'bot');
      return;
    }
    const ext = file.name.split('.').pop().toLowerCase();
    if (!['pdf', 'docx', 'xlsx', 'xls'].includes(ext)) {
      appendMessage('Định dạng không hỗ trợ. Vui lòng dùng PDF, DOCX, XLSX hoặc XLS.', 'bot');
      return;
    }

    const progress = document.getElementById('uploadProgress');
    progress.style.display = 'block';
    document.getElementById('uploadZone').style.opacity = '0.5';

    const formData = new FormData();
    formData.append('file', file);
    formData.append('session_id', sessionId);

    try {
      const res = await fetch('/upload', {
        method: 'POST',
        headers: { 'X-User-Id': userId },
        body: formData
      });
      const data = await res.json();
      if (data.status === 'ok') {
        currentDoc = { filename: data.filename, chunkCount: data.chunk_count };
        updateDocBadge();
        updateSuggestions(true);
        appendBotMessage(
          `✅ Đã tải lên: ${data.filename}\n📄 ${data.chunk_count} đoạn văn bản được xử lý.\n\nBây giờ bạn có thể hỏi tôi về nội dung tài liệu này. Tôi sẽ chỉ trả lời dựa trên tài liệu của bạn.`,
          true
        );
      } else {
        appendBotMessage('Lỗi: ' + (data.error || 'Không thể xử lý tệp.'), false);
      }
    } catch (e) {
      appendBotMessage('Lỗi kết nối khi tải tệp lên.', false);
    } finally {
      progress.style.display = 'none';
      document.getElementById('uploadZone').style.opacity = '1';
      document.getElementById('fileInput').value = '';
    }
  }

  function removeDocument() {
    removeDocumentFromServer();
    currentDoc = null;
    updateDocBadge();
    updateSuggestions(false);
    appendBotMessage('Đã xóa tài liệu. Tôi trở lại chế độ tư vấn F&B thông thường.', false);
  }

  async function removeDocumentFromServer() {
    try {
      await fetch('/upload', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json', 'X-User-Id': userId },
        body: JSON.stringify({ session_id: sessionId })
      });
    } catch (e) { /* ignore */ }
  }

  // ── Chat ─────────────────────────────────────────────────────────────────

  async function sendMessage() {
    const input = document.getElementById('input');
    const msg = input.value.trim();
    if (!msg) return;
    input.value = '';
    appendMessage(msg, 'user');
    const thinking = appendMessage('Đang suy nghĩ...', 'bot thinking');
    document.getElementById('sendBtn').disabled = true;

    try {
      const body = { message: msg };
      if (currentDoc) body.document_filename = currentDoc.filename;

      const res = await fetch('/chat', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-User-Id': userId,
          'X-Session-Id': sessionId
        },
        body: JSON.stringify(body)
      });
      const data = await res.json();
      thinking.remove();
      const isDoc = data.mode === 'document';
      const el = appendBotMessage('', isDoc);
      if (isDoc && data.document) {
        const tag = document.createElement('span');
        tag.className = 'mode-tag';
        tag.textContent = '📄 Trả lời theo tài liệu: ' + data.document;
        el.insertBefore(tag, el.firstChild);
      }
      el.appendChild(document.createTextNode(data.response || data.error || 'Lỗi không xác định'));
    } catch (e) {
      thinking.remove();
      appendBotMessage('Lỗi kết nối tới server. Vui lòng thử lại.', false);
    }
    document.getElementById('sendBtn').disabled = false;
    input.focus();
  }

  function appendMessage(text, cls) {
    const isUser = cls.includes('user');
    const isDoc = cls.includes('doc-mode');
    const isThinking = cls.includes('thinking');
    if (isUser) {
      const group = document.createElement('div');
      group.className = 'msg-group user-group';
      group.innerHTML = `<div class="msg-av user">You</div><div class="msg-body"><div class="msg-sender" style="text-align:right">You</div><div class="msg-card user"></div></div>`;
      group.querySelector('.msg-card').textContent = text;
      const msgs = document.getElementById('messages');
      msgs.appendChild(group);
      msgs.scrollTop = msgs.scrollHeight;
      return group.querySelector('.msg-card');
    } else {
      return appendBotMessage(text, isDoc, isThinking);
    }
  }

  function appendBotMessage(text, isDoc, isThinking) {
    const group = document.createElement('div');
    group.className = 'msg-group';
    const cardClass = 'msg-card' + (isDoc ? ' doc-mode' : ' bot') + (isThinking ? ' thinking' : '');
    group.innerHTML = `<div class="msg-av bot">ZP</div><div class="msg-body"><div class="msg-sender">BD Supporters</div><div class="${cardClass}"></div></div>`;
    if (text) group.querySelector('.msg-card').textContent = text;
    const msgs = document.getElementById('messages');
    msgs.appendChild(group);
    msgs.scrollTop = msgs.scrollHeight;
    return group.querySelector('.msg-card');
  }

  function handleKey(e) {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  }

  function sendSuggestion(btn) {
    document.getElementById('input').value = btn.textContent;
    sendMessage();
  }
</script>
</body>
</html>"""


# ── HTTP Handler ──────────────────────────────────────────────────────────────

class ChatHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML.encode("utf-8"))

    def do_DELETE(self):
        if self.path != "/upload":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}
        session_id = body.get("session_id", "")
        if session_id in document_store:
            del document_store[session_id]
        self._json({"status": "ok"})

    def do_POST(self):
        if self.path == "/upload":
            self._handle_upload()
        elif self.path == "/chat":
            self._handle_chat()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_upload(self):
        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_FILE_SIZE:
            self._json({"status": "error", "error": "Tệp vượt quá giới hạn 200MB."}, 413)
            return

        body = self.rfile.read(length)

        try:
            form = _parse_multipart(body, content_type)
        except Exception as e:
            self._json({"status": "error", "error": f"Không thể parse form: {e}"}, 400)
            return

        if "file" not in form or not form["file"]["filename"]:
            self._json({"status": "error", "error": "Không tìm thấy file trong request."}, 400)
            return

        filename = os.path.basename(form["file"]["filename"])
        file_data = form["file"]["data"]
        session_id = form.get("session_id", {}).get("data", b"default").decode("utf-8", errors="replace")

        try:
            text = extract_text(filename, file_data)
            if not text.strip():
                self._json({"status": "error", "error": "Không thể trích xuất văn bản từ tệp này."}, 422)
                return
            chunks = chunk_text(text)
            document_store[session_id] = {"filename": filename, "chunks": chunks}
            self._json({"status": "ok", "filename": filename, "chunk_count": len(chunks)})
        except ValueError as e:
            self._json({"status": "error", "error": str(e)}, 400)
        except Exception as e:
            self._json({"status": "error", "error": f"Lỗi xử lý tệp: {e}"}, 500)

    def _handle_chat(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        user_id = self.headers.get("X-User-Id", "anonymous")
        session_id = self.headers.get("X-Session-Id", "default-session")

        try:
            payload = json.loads(body)
            message = payload.get("message", "")
            doc_filename = payload.get("document_filename", "")

            # Find relevant chunks if document is loaded for this session
            doc_chunks = []
            if session_id in document_store and doc_filename:
                doc = document_store[session_id]
                doc_chunks = search_chunks(doc["chunks"], message, top_k=6)

            # Build invocation payload
            invoke_payload = {"message": message}
            if doc_chunks:
                invoke_payload["document_chunks"] = doc_chunks
                invoke_payload["document_filename"] = document_store[session_id]["filename"]

            req = urllib.request.Request(
                f"{AGENT_URL}/invocations",
                data=json.dumps(invoke_payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "X-GreenNode-AgentBase-User-Id": user_id,
                    "X-GreenNode-AgentBase-Session-Id": session_id,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                result = json.loads(resp.read())
            self._json(result)

        except urllib.error.HTTPError as e:
            self._json({"error": f"Agent error: {e.code}"}, 502)
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def _json(self, data: dict, code: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    server = HTTPServer(("0.0.0.0", UI_PORT), ChatHandler)
    print(f"UI server running at http://0.0.0.0:{UI_PORT}")
    server.serve_forever()
