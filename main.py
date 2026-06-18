import io
import os
import re
import contextvars
import concurrent.futures
from datetime import datetime

import httpx
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain.agents import create_agent
from langgraph.config import get_config
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

load_dotenv()

_LOCAL = bool(os.environ.get("LOCAL_ONLY", ""))

if not _LOCAL:
    from greennode_agentbase import GreenNodeAgentBaseApp, RequestContext, PingStatus
    from greennode_agentbase.memory import MemoryClient
    from greennode_agentbase.memory.models import MemoryRecordSearchRequest
    from greennode_agent_bridge import AgentBaseMemoryEvents
    app = GreenNodeAgentBaseApp()
else:
    class _Stub:
        @staticmethod
        def entrypoint(fn): return fn
        @staticmethod
        def ping(fn): return fn
    app = _Stub()
    RequestContext = dict
    PingStatus = type("PingStatus", (), {"HEALTHY": "healthy"})()

# ── Document store (session_id -> {filename, chunks}) ─────────────────────────

document_store: dict = {}

# ── File manager store (filename -> {data, size, mimetype, uploaded_at}) ───────

file_manager_store: dict = {}

MIME_TYPES = {
    "pdf":  "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc":  "application/msword",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls":  "application/vnd.ms-excel",
}

# ── File parsing helpers ───────────────────────────────────────────────────────

def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for i, page in enumerate(reader.pages):
            text = page.extract_text() or ""
            if text.strip():
                pages.append(f"[Trang {i + 1}]\n{text}")
        return "\n\n".join(pages)
    except MemoryError:
        raise ValueError("Tài liệu PDF quá phức tạp để xử lý.")


def _extract_docx(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    parts = []
    for para in doc.paragraphs:
        if para.text.strip():
            parts.append(para.text)
    for table in doc.tables:
        rows = [" | ".join(c.text.strip() for c in row.cells) for row in table.rows]
        if rows:
            parts.append("\n".join(rows))
    return "\n\n".join(parts)


def _extract_excel(data: bytes) -> str:
    import pandas as pd
    xl = pd.ExcelFile(io.BytesIO(data))
    parts = []
    for sheet in xl.sheet_names:
        df = xl.parse(sheet).dropna(how="all").fillna("")
        if not df.empty:
            parts.append(f"[Sheet: {sheet}]\n{df.to_string(index=False)}")
    return "\n\n".join(parts)


def _extract_text(filename: str, data: bytes) -> str:
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        return _extract_pdf(data)
    if ext == "docx":
        return _extract_docx(data)
    if ext in ("xlsx", "xls"):
        return _extract_excel(data)
    raise ValueError(f"Định dạng '{ext}' không được hỗ trợ. Dùng PDF, DOCX, XLSX hoặc XLS.")


def _chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> list:
    chunks, start = [], 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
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


def _search_chunks(chunks: list, query: str, top_k: int = 6) -> list:
    if not chunks:
        return []
    q_words = set(re.findall(r"\w+", query.lower()))
    if not q_words:
        return chunks[:top_k]
    scored = sorted(
        [(len(q_words & set(re.findall(r"\w+", c.lower()))), c) for c in chunks],
        reverse=True,
    )
    top = [c for s, c in scored[:top_k] if s > 0]
    return top if top else chunks[:top_k]


# ── Chat UI HTML ───────────────────────────────────────────────────────────────

_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>BD Supporters</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, sans-serif; background: #f6f7fb; height: 100vh; display: flex; overflow: hidden; color: #1f2d3d; }
  /* Sidebar */
  .sidebar { width: 220px; background: #1a2332; display: flex; flex-direction: column; flex-shrink: 0; }
  .sidebar-logo { padding: 16px 16px 14px; border-bottom: 1px solid rgba(255,255,255,0.07); display: flex; align-items: center; gap: 9px; }
  .logo-mark { width: 28px; height: 28px; background: #005AFF; border-radius: 7px; display: flex; align-items: center; justify-content: center; font-size: 0.68rem; font-weight: 700; color: #fff; flex-shrink: 0; }
  .logo-text { color: #fff; font-size: 0.88rem; font-weight: 700; line-height: 1.2; }
  .logo-text small { display: block; color: rgba(255,255,255,0.38); font-size: 0.65rem; font-weight: 400; }
  .sidebar-nav { padding: 10px 8px; flex: 1; }
  .nav-section-label { font-size: 0.62rem; color: rgba(255,255,255,0.28); text-transform: uppercase; letter-spacing: 0.09em; padding: 10px 10px 4px; }
  .nav-item { display: flex; align-items: center; gap: 9px; padding: 7px 10px; border-radius: 6px; color: rgba(255,255,255,0.58); font-size: 0.8rem; cursor: pointer; transition: all 0.15s; margin-bottom: 1px; }
  .nav-item svg { width: 15px; height: 15px; flex-shrink: 0; opacity: 0.75; }
  .nav-item:hover { background: rgba(255,255,255,0.07); color: rgba(255,255,255,0.9); }
  .nav-item.active { background: rgba(0,90,255,0.28); color: #fff; }
  .nav-badge { margin-left: auto; background: #005AFF; color: #fff; font-size: 0.6rem; font-weight: 700; padding: 1px 6px; border-radius: 10px; }
  .nav-badge-internal { margin-left: auto; background: #7C3AED; color: #fff; font-size: 0.6rem; font-weight: 700; padding: 1px 6px; border-radius: 10px; }
  .sidebar-footer { padding: 10px 12px; border-top: 1px solid rgba(255,255,255,0.07); }
  .user-row { display: flex; align-items: center; gap: 8px; }
  .user-avatar { width: 28px; height: 28px; border-radius: 50%; background: #005AFF; display: flex; align-items: center; justify-content: center; font-size: 0.62rem; font-weight: 700; color: #fff; flex-shrink: 0; }
  .user-info .name { color: rgba(255,255,255,0.78); font-size: 0.76rem; font-weight: 500; }
  .user-info .role { color: rgba(255,255,255,0.32); font-size: 0.64rem; }
  .online-dot { width: 7px; height: 7px; border-radius: 50%; background: #00c875; margin-left: auto; }
  /* Main + Pages */
  .main { flex: 1; display: flex; overflow: hidden; min-width: 0; }
  .page { display: none; flex: 1; flex-direction: column; overflow: hidden; min-width: 0; }
  .page.active { display: flex; }
  /* Topbar */
  .topbar { height: 50px; background: #fff; border-bottom: 1px solid #e6e9ef; padding: 0 20px; display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
  .topbar-breadcrumb { flex: 1; display: flex; align-items: center; gap: 6px; font-size: 0.82rem; color: #8f9bb3; }
  .topbar-breadcrumb .crumb-active { color: #1f2d3d; font-weight: 600; }
  .topbar-breadcrumb svg { width: 13px; height: 13px; }
  .topbar-actions { display: flex; align-items: center; gap: 8px; }
  .status-pill { display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; background: #e6faf2; color: #0f6e56; border-radius: 20px; font-size: 0.72rem; font-weight: 500; }
  .status-pill-dot { width: 6px; height: 6px; border-radius: 50%; background: #00c875; }
  .btn-new { padding: 6px 14px; background: #005AFF; color: #fff; border: none; border-radius: 6px; font-size: 0.77rem; font-weight: 600; cursor: pointer; transition: background 0.15s; }
  .btn-new:hover { background: #003DB3; }
  /* Infobar */
  .infobar { background: #fff; border-bottom: 1px solid #e6e9ef; padding: 7px 20px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .infobar-label { font-size: 0.71rem; color: #8f9bb3; }
  .tag { display: inline-flex; align-items: center; gap: 5px; padding: 3px 10px; border-radius: 20px; font-size: 0.71rem; font-weight: 500; }
  .tag-session { background: #eff3fe; color: #1a56db; border: 1px solid #c8d8fc; }
  .tag-doc { background: #edfaf4; color: #0f6e56; border: 1px solid #9fe1cb; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tag-remove { cursor: pointer; opacity: 0.55; margin-left: 2px; }
  .tag-remove:hover { opacity: 1; }
  .btn-new-session { padding: 3px 10px; background: transparent; color: #666; border: 1px solid #dde2eb; border-radius: 20px; cursor: pointer; font-size: 0.71rem; }
  .btn-new-session:hover { background: #f6f7fb; }
  /* Upload zone */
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
  .suggestions { padding: 8px 20px 10px; display: flex; gap: 6px; flex-wrap: wrap; background: #f6f7fb; flex-shrink: 0; }
  .suggestion-btn { padding: 5px 13px; background: #fff; color: #1f2d3d; border: 1px solid #dde2eb; border-radius: 20px; cursor: pointer; font-size: 0.74rem; transition: all 0.15s; }
  .suggestion-btn:hover { background: #eff3fe; color: #005AFF; border-color: #c8d8fc; }
  /* Input area */
  .input-area { background: #fff; border-top: 1px solid #e6e9ef; padding: 12px 20px; display: flex; gap: 10px; align-items: flex-end; flex-shrink: 0; }
  .input-area textarea { flex: 1; padding: 9px 13px; border: 1px solid #dde2eb; border-radius: 8px; resize: none; font-size: 0.83rem; font-family: inherit; outline: none; transition: border 0.18s; color: #1f2d3d; background: #f6f7fb; line-height: 1.5; }
  .input-area textarea:focus { border-color: #005AFF; background: #fff; box-shadow: 0 0 0 3px rgba(0,90,255,0.08); }
  .input-area textarea::placeholder { color: #b0bac9; }
  .send-btn { padding: 9px 20px; background: #005AFF; color: #fff; border: none; border-radius: 8px; cursor: pointer; font-size: 0.83rem; font-weight: 600; transition: background 0.15s; white-space: nowrap; }
  .send-btn:hover { background: #003DB3; }
  .send-btn:disabled { background: #c5cee0; cursor: not-allowed; }
  /* Documents page (Notebook LM style) */
  .doc-layout { flex: 1; display: flex; overflow: hidden; }
  .doc-sources { width: 300px; background: #fff; border-right: 1px solid #e6e9ef; display: flex; flex-direction: column; flex-shrink: 0; }
  .doc-sources-header { padding: 14px 16px; border-bottom: 1px solid #e6e9ef; display: flex; align-items: center; justify-content: space-between; position: relative; }
  .doc-sources-header span { font-size: 0.82rem; font-weight: 700; color: #1f2d3d; }
  .doc-sources-list { flex: 1; overflow-y: auto; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; }
  .source-card { padding: 9px 12px; border: 1px solid #e6e9ef; border-radius: 8px; display: flex; align-items: center; gap: 8px; cursor: pointer; transition: all 0.15s; background: #fafbfd; }
  .source-card:hover { border-color: #c8d8fc; background: #f0f5ff; }
  .source-card.active-src { border-color: #005AFF; background: #eff3fe; }
  .source-card .src-icon { font-size: 1.1rem; flex-shrink: 0; }
  .source-card .src-name { flex: 1; font-size: 0.78rem; font-weight: 500; color: #1f2d3d; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .source-card .src-type { font-size: 0.62rem; padding: 2px 6px; border-radius: 10px; font-weight: 600; }
  .src-type-pdf { background: #fee2e2; color: #991b1b; }
  .src-type-xlsx, .src-type-xls { background: #dcfce7; color: #166534; }
  .src-type-docx { background: #dbeafe; color: #1e40af; }
  .src-type-url { background: #f3e8ff; color: #6b21a8; }
  .source-card .src-del { font-size: 0.75rem; color: #8f9bb3; cursor: pointer; padding: 2px 4px; border-radius: 4px; }
  .source-card .src-del:hover { color: #e24b4a; background: #fee2e2; }
  .doc-empty { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; color: #b0bac9; padding: 20px; text-align: center; }
  .doc-empty .empty-icon { font-size: 2.5rem; }
  .doc-empty p { font-size: 0.78rem; line-height: 1.5; }
  .btn-add-src { padding: 5px 12px; background: #005AFF; color: #fff; border: none; border-radius: 6px; font-size: 0.74rem; font-weight: 600; cursor: pointer; }
  .btn-add-src:hover { background: #003DB3; }
  .add-src-dropdown { position: absolute; top: 100%; left: 0; background: #fff; border: 1px solid #e6e9ef; border-radius: 8px; box-shadow: 0 4px 12px rgba(0,0,0,0.08); padding: 4px; z-index: 100; min-width: 200px; margin-top: 4px; }
  .add-src-option { padding: 7px 12px; border-radius: 6px; font-size: 0.78rem; cursor: pointer; display: flex; align-items: center; gap: 8px; }
  .add-src-option:hover { background: #f0f5ff; color: #005AFF; }
  .doc-chat { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
  .doc-chat-header { padding: 0 20px; height: 50px; background: #fff; border-bottom: 1px solid #e6e9ef; display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
  .doc-chat-header .title { font-size: 0.88rem; font-weight: 600; color: #1f2d3d; }
  .doc-chat-header .subtitle { font-size: 0.72rem; color: #8f9bb3; margin-left: 4px; }
  .url-input-wrap { padding: 8px 12px; background: #f6f7fb; border-top: 1px solid #e6e9ef; display: none; }
  .url-input-wrap input { width: 100%; padding: 7px 10px; border: 1px solid #dde2eb; border-radius: 6px; font-size: 0.78rem; outline: none; }
  .url-input-wrap input:focus { border-color: #005AFF; }
  .url-input-actions { display: flex; gap: 6px; margin-top: 5px; }
  .url-input-actions button { padding: 4px 10px; border-radius: 5px; font-size: 0.73rem; font-weight: 600; cursor: pointer; border: none; }
  .btn-url-confirm { background: #005AFF; color: #fff; }
  .btn-url-cancel { background: #f6f7fb; color: #666; border: 1px solid #dde2eb !important; }
</style>
</head>
<body>

<div class="sidebar">
  <div class="sidebar-logo">
    <div class="logo-mark">ZP</div>
    <div class="logo-text">Zalopay<small>BD Supporters</small></div>
  </div>
  <div class="sidebar-nav">
    <div class="nav-section-label">Workspace</div>
    <div class="nav-item active" id="nav-market-advisor" onclick="switchPage('market-advisor')">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 12h.01M12 12h.01M16 12h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z"/></svg>
      Market Advisor <span class="nav-badge">Live</span>
    </div>
    <div class="nav-item" id="nav-bd-supporters" onclick="switchPage('bd-supporters')">
      <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0zm6 3a2 2 0 11-4 0 2 2 0 014 0zM7 10a2 2 0 11-4 0 2 2 0 014 0z"/></svg>
      Zalopay BD Supporters <span class="nav-badge-internal">Internal</span>
    </div>
    <div class="nav-item" id="nav-documents" onclick="switchPage('documents')">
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
      <div class="user-avatar">BD</div>
      <div class="user-info"><div class="name">BD Supporters</div><div class="role">AI Agent</div></div>
      <div class="online-dot"></div>
    </div>
    <button onclick="alert('JS OK - version 2')" style="margin-top:8px;width:100%;padding:4px;background:#005AFF22;color:#aac4ff;border:1px solid #005AFF44;border-radius:5px;font-size:0.65rem;cursor:pointer;">🔧 Test JS</button>
  </div>
</div>

<div class="main">

  <!-- PAGE 1: Market Advisor -->
  <div class="page active" id="page-market-advisor">
    <div class="topbar">
      <div class="topbar-breadcrumb">
        <span>Zalopay</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span>BD Supporters</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span class="crumb-active">Market Advisor</span>
      </div>
      <div class="topbar-actions">
        <div class="status-pill"><span class="status-pill-dot"></span>Agent online</div>
        <button class="btn-new" onclick="newPageSession('market-advisor')">+ Phiên mới</button>
      </div>
    </div>
    <div class="infobar">
      <span class="infobar-label">Phiên:</span>
      <span class="tag tag-session" id="sessionLabel-ma"></span>
      <button class="btn-new-session" onclick="newPageSession('market-advisor')">Phiên mới</button>
      <span id="docBadge-ma" style="display:none" class="tag tag-doc">
        📄 <span id="docName-ma"></span>
        <span class="tag-remove" onclick="removeDocument('market-advisor')" title="Xóa tài liệu">✕</span>
      </span>
    </div>
    <div class="upload-wrap">
      <div class="upload-zone" id="uploadZone-ma" onclick="document.getElementById('fileInput-ma').click()"
           ondragover="onDragOver(event,'ma')" ondragleave="onDragLeave(event,'ma')" ondrop="onDrop(event,'market-advisor')">
        <input type="file" id="fileInput-ma" accept=".pdf,.docx,.xlsx,.xls" onchange="uploadFile(this.files[0],'market-advisor')">
        📎 Kéo thả hoặc nhấn để tải lên PDF / Word / Excel — tối đa 200MB
      </div>
      <div class="upload-progress" id="uploadProgress-ma">⏳ Đang xử lý tài liệu...</div>
    </div>
    <div class="chat-messages" id="messages-ma">
      <div class="msg-group">
        <div class="msg-av bot">BD</div>
        <div class="msg-body">
          <div class="msg-sender">BD Supporters</div>
          <div class="msg-card bot">Xin chào! Tôi là chuyên gia tư vấn thị trường F&amp;B Việt Nam. Bạn có thể hỏi về thị trường, hoặc tải lên tài liệu để tôi phân tích theo nguồn của bạn. 🍵</div>
        </div>
      </div>
    </div>
    <div class="suggestions" id="suggestions-ma">
      <button class="suggestion-btn" data-page="market-advisor">Quy mô thị trường F&amp;B 2026</button>
      <button class="suggestion-btn" data-page="market-advisor">Xu hướng F&amp;B Việt Nam 2026</button>
      <button class="suggestion-btn" data-page="market-advisor">Dự báo tăng trưởng ngành 2026</button>
      <button class="suggestion-btn" data-page="market-advisor">Cơ hội đầu tư F&amp;B 2026</button>
    </div>
    <div class="input-area">
      <textarea id="input-ma" rows="2" placeholder="Nhập câu hỏi về thị trường F&B..." onkeydown="handleKey(event,'market-advisor')"></textarea>
      <button class="send-btn" id="sendBtn-ma" onclick="sendMessage('market-advisor')">Gửi &#9658;</button>
    </div>
  </div>

  <!-- PAGE 2: Zalopay BD Supporters (document-only chatbot) -->
  <div class="page" id="page-bd-supporters">
    <div class="topbar">
      <div class="topbar-breadcrumb">
        <span>Zalopay</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span>BD Supporters</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span class="crumb-active">Zalopay BD Supporters</span>
      </div>
      <div class="topbar-actions">
        <div class="status-pill"><span class="status-pill-dot"></span>BD Internal</div>
        <button class="btn-new" onclick="newPageSession('bd-supporters')">+ Phiên mới</button>
      </div>
    </div>
    <div class="infobar">
      <span class="infobar-label">Phiên:</span>
      <span class="tag tag-session" id="sessionLabel-bd"></span>
      <button class="btn-new-session" onclick="newPageSession('bd-supporters')">Phiên mới</button>
      <span id="docBadge-bd" style="display:none" class="tag tag-doc">
        📄 <span id="docName-bd"></span>
        <span class="tag-remove" onclick="removeDocument('bd-supporters')" title="Xóa tài liệu">✕</span>
      </span>
    </div>
    <div class="upload-wrap">
      <div style="padding:9px 14px;border:1.5px solid #e6e9ef;border-radius:8px;background:#fafbfd;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span style="font-size:0.74rem;color:#8f9bb3;white-space:nowrap;flex-shrink:0;">📂 Tài liệu:</span>
        <div id="bd-doc-chips" style="display:flex;gap:6px;flex:1;flex-wrap:wrap;min-height:24px;align-items:center;">
          <span style="font-size:0.73rem;color:#b0bac9;font-style:italic;">Đang tải...</span>
        </div>
        <button onclick="loadBdDocList()" style="padding:3px 9px;background:#fff;border:1px solid #dde2eb;border-radius:5px;font-size:0.72rem;cursor:pointer;white-space:nowrap;flex-shrink:0;">🔄</button>
      </div>
      <div class="upload-progress" id="uploadProgress-bd">⏳ Đang tải tài liệu...</div>
    </div>
    <div id="bd-no-doc-notice" style="margin:8px 20px 0;padding:10px 14px;background:#fef9ec;border:1px solid #fcd34d;border-radius:8px;font-size:0.78rem;color:#92400e;display:flex;align-items:center;gap:8px;">
      ⚠️ <span>Chatbot Zalopay BD Supporters chỉ đọc File bao gồm PDF, Excel, Word đã được tải lên mục <strong>Documents</strong> bên dưới. Hãy tải tài liệu vào mục Documents bên dưới để bắt đầu hỏi đáp.</span>
    </div>
    <div class="chat-messages" id="messages-bd">
      <div class="msg-group">
        <div class="msg-av bot">ZP</div>
        <div class="msg-body">
          <div class="msg-sender">Zalopay BD Supporters</div>
          <div class="msg-card bot">Xin chào! Tôi là trợ lý nội bộ Zalopay BD. Tôi chỉ đọc File bao gồm PDF, Excel, Word đã được tải lên mục Documents bên dưới — không tìm kiếm thông tin bên ngoài. Hãy tải tài liệu vào mục Documents bên dưới để bắt đầu. 🔒</div>
        </div>
      </div>
    </div>
    <div class="suggestions" id="suggestions-bd">
      <button class="suggestion-btn" data-page="bd-supporters">Tóm tắt nội dung tài liệu</button>
      <button class="suggestion-btn" data-page="bd-supporters">Các điểm chính trong tài liệu</button>
      <button class="suggestion-btn" data-page="bd-supporters">Số liệu quan trọng trong tài liệu</button>
      <button class="suggestion-btn" data-page="bd-supporters">So sánh các mục trong tài liệu</button>
    </div>
    <div class="input-area">
      <textarea id="input-bd" rows="2" placeholder="Hỏi về nội dung tài liệu đã tải lên..." onkeydown="handleKey(event,'bd-supporters')"></textarea>
      <button class="send-btn" id="sendBtn-bd" onclick="sendMessage('bd-supporters')">Gửi &#9658;</button>
    </div>
  </div>

  <!-- PAGE 3: Documents — File Manager -->
  <div class="page" id="page-documents">
    <div class="topbar">
      <div class="topbar-breadcrumb">
        <span>Zalopay</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span>BD Supporters</span>
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7"/></svg>
        <span class="crumb-active">Documents</span>
      </div>
      <div class="topbar-actions">
        <label for="fileInput-mgr" class="btn-new" style="cursor:pointer;">+ Tải lên file</label>
        <input type="file" id="fileInput-mgr" accept=".pdf,.docx,.doc,.xlsx,.xls" style="display:none" onchange="uploadToManager(this.files[0])">
      </div>
    </div>
    <div style="padding:14px 20px 8px;border-bottom:1px solid #e6e9ef;background:#fff;flex-shrink:0;display:flex;align-items:center;justify-content:space-between;">
      <div>
        <span style="font-size:0.88rem;font-weight:600;color:#1f2d3d;">Quản lý tài liệu nội bộ</span>
        <span style="font-size:0.72rem;color:#8f9bb3;margin-left:10px;">Lưu trữ và quản lý các file PDF, Word, Excel của BD</span>
      </div>
      <span id="fileCount" style="font-size:0.72rem;color:#8f9bb3;"></span>
    </div>
    <div id="uploadProgressMgr" style="display:none;padding:8px 20px;background:#eff3fe;border-bottom:1px solid #c8d8fc;font-size:0.76rem;color:#005AFF;">
      ⏳ Đang tải lên...
    </div>
    <div style="flex:1;overflow-y:auto;padding:16px 20px;background:#f6f7fb;" id="fileManagerList">
      <div id="fileManagerEmpty" style="display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;gap:10px;color:#b0bac9;">
        <div style="font-size:3rem;">📂</div>
        <div style="font-size:0.85rem;font-weight:500;">Chưa có tài liệu nào</div>
        <div style="font-size:0.76rem;">Nhấn "Tải lên file" để thêm tài liệu nội bộ</div>
        <label for="fileInput-mgr" class="btn-new" style="margin-top:6px;cursor:pointer;">+ Tải lên file đầu tiên</label>
      </div>
      <div id="fileGrid" style="display:none;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;"></div>
    </div>
  </div>

</div>
<script>
  window.onerror = function(msg, src, line) {
    var el = document.getElementById('__jserr');
    if (!el) {
      el = document.createElement('div');
      el.id = '__jserr';
      el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#c0392b;color:#fff;padding:8px 14px;font-size:0.72rem;z-index:99999;';
      document.body.appendChild(el);
    }
    el.textContent = 'Lỗi JS: ' + msg + ' (dòng ' + line + ')';
    return false;
  };
  window.addEventListener('unhandledrejection', function(e) {
    var el = document.getElementById('__jserr');
    if (!el) {
      el = document.createElement('div');
      el.id = '__jserr';
      el.style.cssText = 'position:fixed;top:0;left:0;right:0;background:#c0392b;color:#fff;padding:8px 14px;font-size:0.72rem;z-index:99999;';
      document.body.appendChild(el);
    }
    el.textContent = 'Lỗi async: ' + (e.reason && e.reason.message ? e.reason.message : e.reason);
  });

  var userId = localStorage.getItem('fnb_user_id');
  if (!userId) {
    userId = 'user-' + Math.random().toString(36).substr(2, 9);
    localStorage.setItem('fnb_user_id', userId);
  }

  function newSessionId() {
    return 'sess-' + Math.random().toString(36).substr(2, 9) + '-' + Date.now();
  }

  var chatState = {
    'market-advisor': { sessionId: newSessionId(), currentDoc: null },
    'bd-supporters':  { sessionId: newSessionId(), currentDoc: null }
  };

  var pageSuffix = { 'market-advisor': 'ma', 'bd-supporters': 'bd' };
  var pageAvatar = { 'market-advisor': 'BD', 'bd-supporters': 'ZP' };
  var pageSender = { 'market-advisor': 'BD Supporters', 'bd-supporters': 'Zalopay BD Supporters' };

  function switchPage(name) {
    document.querySelectorAll('.page').forEach(function(p) { p.classList.remove('active'); });
    document.querySelectorAll('.nav-item').forEach(function(n) { n.classList.remove('active'); });
    document.getElementById('page-' + name).classList.add('active');
    document.getElementById('nav-' + name).classList.add('active');
    if (name === 'documents') loadFileManager();
    if (name === 'bd-supporters') loadBdDocList();
  }

  function updateSessionLabel(page) {
    var sfx = pageSuffix[page];
    var el = document.getElementById('sessionLabel-' + sfx);
    if (el) el.textContent = chatState[page].sessionId.split('-').slice(0, 2).join('-');
  }
  updateSessionLabel('market-advisor');
  updateSessionLabel('bd-supporters');

  function newPageSession(page) {
    var st = chatState[page];
    if (st.currentDoc) removeDocumentFromServer(st.sessionId);
    st.sessionId = newSessionId();
    st.currentDoc = null;
    updateDocBadge(page);
    updateSuggestions(page, false);
    var sfx = pageSuffix[page];
    var av = pageAvatar[page];
    var sender = pageSender[page];
    var welcomeText = page === 'bd-supporters'
      ? 'Xin chào! Tôi là trợ lý nội bộ Zalopay BD. Hãy tải lên tài liệu để bắt đầu. 🔒'
      : 'Xin chào! Tôi là chuyên gia tư vấn thị trường F&B Việt Nam. Phiên mới bắt đầu! 🍵';
    document.getElementById('messages-' + sfx).innerHTML =
      '<div class="msg-group"><div class="msg-av bot">' + av + '</div><div class="msg-body"><div class="msg-sender">' + sender + '</div><div class="msg-card bot">' + welcomeText + '</div></div></div>';
    if (page === 'bd-supporters') {
      document.getElementById('bd-no-doc-notice').style.display = 'flex';
    }
    updateSessionLabel(page);
  }

  function updateDocBadge(page) {
    var sfx = pageSuffix[page];
    var badge = document.getElementById('docBadge-' + sfx);
    var st = chatState[page];
    if (!badge) return;
    if (st.currentDoc) {
      document.getElementById('docName-' + sfx).textContent = st.currentDoc.filename;
      badge.style.display = 'inline-flex';
      if (page === 'bd-supporters') {
        document.getElementById('bd-no-doc-notice').style.display = 'none';
      }
    } else {
      badge.style.display = 'none';
      if (page === 'bd-supporters') {
        document.getElementById('bd-no-doc-notice').style.display = 'flex';
      }
    }
  }

  function updateSuggestions(page, hasDoc) {
    var sfx = pageSuffix[page];
    var el = document.getElementById('suggestions-' + sfx);
    if (!el) return;
    if (hasDoc) {
      el.innerHTML =
        '<button class="suggestion-btn" data-page="' + page + '">Tóm tắt nội dung tài liệu</button>' +
        '<button class="suggestion-btn" data-page="' + page + '">Các điểm chính trong tài liệu</button>' +
        '<button class="suggestion-btn" data-page="' + page + '">Số liệu quan trọng trong tài liệu</button>';
    } else if (page === 'market-advisor') {
      el.innerHTML =
        '<button class="suggestion-btn" data-page="market-advisor">Quy mô thị trường F&amp;B 2026</button>' +
        '<button class="suggestion-btn" data-page="market-advisor">Xu hướng F&amp;B Việt Nam 2026</button>' +
        '<button class="suggestion-btn" data-page="market-advisor">Dự báo tăng trưởng ngành 2026</button>' +
        '<button class="suggestion-btn" data-page="market-advisor">Cơ hội đầu tư F&amp;B 2026</button>';
    } else if (page === 'bd-supporters') {
      el.innerHTML =
        '<button class="suggestion-btn" data-page="bd-supporters">Tóm tắt nội dung tài liệu</button>' +
        '<button class="suggestion-btn" data-page="bd-supporters">Các điểm chính trong tài liệu</button>' +
        '<button class="suggestion-btn" data-page="bd-supporters">Số liệu quan trọng trong tài liệu</button>' +
        '<button class="suggestion-btn" data-page="bd-supporters">So sánh các mục trong tài liệu</button>';
    }
  }

  function onDragOver(e, sfx) { e.preventDefault(); document.getElementById('uploadZone-' + sfx).classList.add('dragover'); }
  function onDragLeave(e, sfx) { document.getElementById('uploadZone-' + sfx).classList.remove('dragover'); }
  function onDrop(e, page) {
    var sfx = pageSuffix[page];
    e.preventDefault();
    document.getElementById('uploadZone-' + sfx).classList.remove('dragover');
    var file = e.dataTransfer.files[0];
    if (file) uploadFile(file, page);
  }

  function readFileAsBase64(file) {
    return new Promise(function(resolve, reject) {
      var reader = new FileReader();
      reader.onload = function(e) { resolve(e.target.result.split(',')[1]); };
      reader.onerror = reject;
      reader.readAsDataURL(file);
    });
  }

  async function uploadFile(file, page) {
    if (!file) return;
    var sfx = pageSuffix[page];
    if (file.size > 200 * 1024 * 1024) { appendBotMessage(page, 'Tệp quá lớn. Tối đa 200MB.', false); return; }
    var ext = file.name.split('.').pop().toLowerCase();
    if (!['pdf', 'docx', 'xlsx', 'xls'].includes(ext)) {
      appendBotMessage(page, 'Định dạng không hỗ trợ. Vui lòng dùng PDF, DOCX, XLSX hoặc XLS.', false); return;
    }
    var progress = document.getElementById('uploadProgress-' + sfx);
    progress.style.display = 'block';
    var zoneEl = document.getElementById('uploadZone-' + sfx); if (zoneEl) zoneEl.style.opacity = '0.5';
    var b64 = await readFileAsBase64(file);
    var payload = JSON.stringify({ filename: file.name, data: b64, session_id: chatState[page].sessionId });
    try {
      var res = await fetch('/upload', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-User-Id': userId }, body: payload });
      var data = await res.json();
      if (data.status === 'ok') {
        chatState[page].currentDoc = { filename: data.filename, chunkCount: data.chunk_count };
        updateDocBadge(page);
        updateSuggestions(page, true);
        appendBotMessage(page, '✅ Đã tải lên: ' + data.filename + '\\n📄 ' + data.chunk_count + ' đoạn văn bản được xử lý.\\n\\nBây giờ bạn có thể hỏi tôi về nội dung tài liệu này.', true);
      } else {
        appendBotMessage(page, 'Lỗi: ' + (data.error || 'Không thể xử lý tệp.'), false);
      }
    } catch (err) {
      appendBotMessage(page, 'Lỗi kết nối khi tải tệp lên.', false);
    } finally {
      progress.style.display = 'none';
      var zoneEl2 = document.getElementById('uploadZone-' + sfx); if (zoneEl2) zoneEl2.style.opacity = '1';
      var inputEl = document.getElementById('fileInput-' + sfx); if (inputEl) inputEl.value = '';
    }
  }

  function removeDocument(page) {
    removeDocumentFromServer(chatState[page].sessionId);
    chatState[page].currentDoc = null;
    updateDocBadge(page);
    updateSuggestions(page, false);
    appendBotMessage(page, 'Đã xóa tài liệu.', false);
  }

  async function removeDocumentFromServer(sid) {
    try {
      await fetch('/upload', { method: 'DELETE', headers: { 'Content-Type': 'application/json', 'X-User-Id': userId }, body: JSON.stringify({ session_id: sid }) });
    } catch (err) {}
  }

  async function sendMessage(page) {
    var sfx = pageSuffix[page];
    var input = document.getElementById('input-' + sfx);
    var msg = input.value.trim();
    if (!msg) return;
    input.value = '';
    appendUserMessage(page, msg);
    var thinking = appendBotMessage(page, 'Đang suy nghĩ...', false, true);
    var btnEl = document.getElementById('sendBtn-' + sfx);
    try {
      if (btnEl) btnEl.disabled = true;
      var st = chatState[page];
      var body = { message: msg };
      if (st.currentDoc) body.document_filename = st.currentDoc.filename;
      if (page === 'bd-supporters') body.bd_mode = true;
      var res = await fetch('/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-User-Id': userId, 'X-Session-Id': st.sessionId },
        body: JSON.stringify(body)
      });
      var data = await res.json();
      if (thinking && thinking.closest) {
        var thinkGrp = thinking.closest('.msg-group');
        if (thinkGrp) thinkGrp.remove();
      }
      var isDoc = data.mode === 'document';
      var el = appendBotMessage(page, '', isDoc);
      if (isDoc && data.document) {
        var tag = document.createElement('span');
        tag.className = 'mode-tag';
        tag.textContent = 'Tra loi theo tai lieu: ' + data.document;
        el.insertBefore(tag, el.firstChild);
      }
      el.appendChild(document.createTextNode(data.response || data.error || 'Loi khong xac dinh'));
    } catch (err) {
      try {
        if (thinking && thinking.closest) {
          var tg = thinking.closest('.msg-group');
          if (tg) tg.remove();
        }
      } catch(e2) {}
      appendBotMessage(page, 'Loi ket noi toi server. Vui long thu lai. (' + (err.message || err) + ')', false);
    } finally {
      if (btnEl) btnEl.disabled = false;
      if (input) input.focus();
    }
  }

  function appendUserMessage(page, text) {
    var sfx = pageSuffix[page];
    var group = document.createElement('div');
    group.className = 'msg-group user-group';
    group.innerHTML = '<div class="msg-av user">You</div><div class="msg-body"><div class="msg-sender" style="text-align:right">You</div><div class="msg-card user"></div></div>';
    group.querySelector('.msg-card').textContent = text;
    var msgs = document.getElementById('messages-' + sfx);
    msgs.appendChild(group);
    msgs.scrollTop = msgs.scrollHeight;
  }

  function appendBotMessage(page, text, isDoc, isThinking) {
    var sfx = pageSuffix[page];
    var av = pageAvatar[page];
    var sender = pageSender[page];
    var group = document.createElement('div');
    group.className = 'msg-group';
    var cardCls = 'msg-card' + (isDoc ? ' doc-mode' : ' bot') + (isThinking ? ' thinking' : '');
    group.innerHTML = '<div class="msg-av bot">' + av + '</div><div class="msg-body"><div class="msg-sender">' + sender + '</div><div class="' + cardCls + '"></div></div>';
    if (text) group.querySelector('.msg-card').textContent = text;
    var msgs = document.getElementById('messages-' + sfx);
    msgs.appendChild(group);
    msgs.scrollTop = msgs.scrollHeight;
    return group.querySelector('.msg-card');
  }

  function handleKey(e, page) {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(page); }
  }

  document.addEventListener('click', function(e) {
    var sugBtn = e.target.closest('.suggestion-btn[data-page]');
    if (sugBtn) {
      var page = sugBtn.getAttribute('data-page');
      var sfx = pageSuffix[page];
      if (!sfx) return;
      var input = document.getElementById('input-' + sfx);
      if (!input) return;
      input.value = sugBtn.textContent.trim();
      sendMessage(page);
      return;
    }
    var delBtn = e.target.closest('button[data-delete-file]');
    if (delBtn) {
      var filename = decodeURIComponent(delBtn.getAttribute('data-delete-file'));
      deleteManagerFile(filename);
    }
  });

  /* ── BD Doc Picker ── */
  async function loadBdDocList() {
    var container = document.getElementById('bd-doc-chips');
    if (!container) return;
    try {
      var res = await fetch('/files', { headers: { 'X-User-Id': userId } });
      var data = await res.json();
      var files = (data.files || []).filter(function(f) { return f.chunk_count > 0; });
      if (files.length === 0) {
        container.innerHTML = '<span style="font-size:0.73rem;color:#b0bac9;font-style:italic;">Chưa có tài liệu nào trong Documents — hãy tải lên từ mục Documents.</span>';
        return;
      }
      var iconMap = {'application/pdf':'📄','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet':'📊','application/vnd.ms-excel':'📊','application/vnd.openxmlformats-officedocument.wordprocessingml.document':'📝','application/msword':'📝'};
      var currentFilename = chatState['bd-supporters'].currentDoc ? chatState['bd-supporters'].currentDoc.filename : '';
      container.innerHTML = files.map(function(f) {
        var icon = iconMap[f.mimetype] || '📁';
        var isActive = currentFilename === f.filename;
        var baseStyle = 'display:inline-flex;align-items:center;gap:4px;padding:3px 10px;border-radius:20px;font-size:0.72rem;cursor:pointer;border:1px solid;transition:all 0.15s;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
        var style = isActive ? baseStyle + 'background:#edfaf4;color:#0f6e56;border-color:#9fe1cb;font-weight:600;' : baseStyle + 'background:#fff;color:#1f2d3d;border-color:#dde2eb;';
        var label = f.filename.length > 22 ? f.filename.substring(0,20) + '...' : f.filename;
        return '<span style="' + style + '" data-fn="' + encodeURIComponent(f.filename) + '" onclick="activateBdDoc(this.dataset.fn)" title="' + f.filename + ' (' + f.chunk_count + ' đoạn)">' + icon + ' ' + label + '</span>';
      }).join('');
    } catch(e) {
      container.innerHTML = '<span style="font-size:0.73rem;color:#e24b4a;">Lỗi tải danh sách tài liệu.</span>';
    }
  }

  async function activateBdDoc(encodedFilename) {
    var filename = decodeURIComponent(encodedFilename);
    var progress = document.getElementById('uploadProgress-bd');
    if (progress) progress.style.display = 'block';
    try {
      var res = await fetch('/files/activate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-User-Id': userId },
        body: JSON.stringify({ filename: filename, session_id: chatState['bd-supporters'].sessionId })
      });
      var data = await res.json();
      if (data.status === 'ok') {
        chatState['bd-supporters'].currentDoc = { filename: data.filename, chunkCount: data.chunk_count };
        updateDocBadge('bd-supporters');
        updateSuggestions('bd-supporters', true);
        appendBotMessage('bd-supporters', '✅ Đã chọn tài liệu: ' + data.filename + '\\n📄 ' + data.chunk_count + ' đoạn văn bản sẵn sàng.\\n\\nBây giờ bạn có thể hỏi tôi về nội dung tài liệu này.', true);
        loadBdDocList();
      } else {
        appendBotMessage('bd-supporters', 'Lỗi: ' + (data.error || 'Không thể tải tài liệu.'), false);
      }
    } catch(err) {
      appendBotMessage('bd-supporters', 'Lỗi kết nối khi chọn tài liệu.', false);
    } finally {
      if (progress) progress.style.display = 'none';
    }
  }

  loadBdDocList();

  /* ── File Manager ── */
  var fileManagerFiles = [];

  async function loadFileManager() {
    try {
      var res = await fetch('/files', { headers: { 'X-User-Id': userId } });
      var data = await res.json();
      fileManagerFiles = data.files || [];
      renderFileManager();
    } catch(e) { renderFileManager(); }
  }

  function renderFileManager() {
    var grid = document.getElementById('fileGrid');
    var empty = document.getElementById('fileManagerEmpty');
    var count = document.getElementById('fileCount');
    count.textContent = fileManagerFiles.length + ' file';
    if (fileManagerFiles.length === 0) {
      grid.style.display = 'none';
      empty.style.display = 'flex';
      return;
    }
    empty.style.display = 'none';
    grid.style.display = 'grid';
    grid.innerHTML = '';
    var iconMap = { 'application/pdf': '📄', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '📊', 'application/vnd.ms-excel': '📊', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '📝', 'application/msword': '📝' };
    var colorMap = { 'application/pdf': '#fee2e2:#991b1b', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '#dcfce7:#166534', 'application/vnd.ms-excel': '#dcfce7:#166534', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '#dbeafe:#1e40af', 'application/msword': '#dbeafe:#1e40af' };
    fileManagerFiles.forEach(function(f) {
      var icon = iconMap[f.mimetype] || '📁';
      var colors = (colorMap[f.mimetype] || '#f3f4f6:#374151').split(':');
      var bgColor = colors[0], textColor = colors[1];
      var sizeKb = f.size < 1024 ? f.size + ' B' : (f.size < 1024*1024 ? Math.round(f.size/1024) + ' KB' : (f.size/(1024*1024)).toFixed(1) + ' MB');
      var card = document.createElement('div');
      card.style.cssText = 'background:#fff;border:1px solid #e6e9ef;border-radius:10px;padding:14px;display:flex;flex-direction:column;gap:8px;';
      card.innerHTML =
        '<div style="display:flex;align-items:center;gap:8px;">' +
          '<div style="width:36px;height:36px;border-radius:8px;background:' + bgColor + ';display:flex;align-items:center;justify-content:center;font-size:1.2rem;flex-shrink:0;">' + icon + '</div>' +
          '<div style="flex:1;min-width:0;">' +
            '<div style="font-size:0.78rem;font-weight:600;color:#1f2d3d;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="' + f.filename + '">' + f.filename + '</div>' +
            '<div style="font-size:0.66rem;color:#8f9bb3;margin-top:2px;">' + sizeKb + ' · ' + f.uploaded_at + '</div>' +
          '</div>' +
        '</div>' +
        '<div style="display:flex;gap:6px;">' +
          '<a href="/files/' + encodeURIComponent(f.filename) + '" download="' + f.filename + '" style="flex:1;padding:5px 0;background:#eff3fe;color:#005AFF;border:1px solid #c8d8fc;border-radius:6px;font-size:0.72rem;font-weight:600;text-align:center;text-decoration:none;">⬇ Tải xuống</a>' +
          '<button data-delete-file="' + encodeURIComponent(f.filename) + '" style="padding:5px 10px;background:#fff;color:#e24b4a;border:1px solid #f09595;border-radius:6px;font-size:0.72rem;font-weight:600;cursor:pointer;">🗑</button>' +
        '</div>';
      grid.appendChild(card);
    });
  }

  async function uploadToManager(file) {
    if (!file) return;
    if (file.size > 200 * 1024 * 1024) { alert('Tệp quá lớn. Tối đa 200MB.'); return; }
    var ext = file.name.split('.').pop().toLowerCase();
    if (!['pdf', 'docx', 'doc', 'xlsx', 'xls'].includes(ext)) { alert('Định dạng không hỗ trợ. Vui lòng dùng PDF, Word hoặc Excel.'); return; }
    var prog = document.getElementById('uploadProgressMgr');
    prog.style.display = 'block';
    var b64 = await readFileAsBase64(file);
    var payload = JSON.stringify({ filename: file.name, data: b64, save_to_manager: true });
    try {
      var res = await fetch('/upload', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-User-Id': userId }, body: payload });
      var data = await res.json();
      if (data.status === 'ok') {
        await loadFileManager();
      } else {
        alert('Lỗi: ' + (data.error || 'Không thể tải lên.'));
      }
    } catch(e) {
      alert('Lỗi kết nối khi tải lên.');
    } finally {
      prog.style.display = 'none';
      document.getElementById('fileInput-mgr').value = '';
    }
  }

  async function deleteManagerFile(filename) {
    if (!confirm('Xóa file "' + filename + '"?')) return;
    try {
      await fetch('/files', { method: 'DELETE', headers: { 'Content-Type': 'application/json', 'X-User-Id': userId }, body: JSON.stringify({ filename: filename }) });
      await loadFileManager();
    } catch(e) { alert('Lỗi khi xóa file.'); }
  }

</script>
</body>
</html>"""


# ── UI route handlers ──────────────────────────────────────────────────────────

async def _handle_ui(request: Request):
    return HTMLResponse(_HTML)


async def _handle_upload(request: Request):
    if request.method == "POST":
        try:
            import base64 as _base64
            ct = request.headers.get("content-type", "")
            if "application/json" in ct:
                body = await request.json()
                filename = os.path.basename(body.get("filename", ""))
                b64 = body.get("data", "")
                session_id = body.get("session_id", "default")
                save_to_manager = bool(body.get("save_to_manager", False))
                if not filename or not b64:
                    return JSONResponse({"status": "error", "error": "Không tìm thấy file."}, status_code=400)
                try:
                    data = _base64.b64decode(b64)
                except Exception:
                    return JSONResponse({"status": "error", "error": "Dữ liệu file không hợp lệ."}, status_code=400)
            else:
                form = await request.form()
                file = form.get("file")
                session_id = form.get("session_id", "default")
                save_to_manager = form.get("save_to_manager", "false") == "true"
                if not file or not getattr(file, "filename", None):
                    return JSONResponse({"status": "error", "error": "Không tìm thấy file."}, status_code=400)
                filename = os.path.basename(file.filename)
                data = await file.read()
            if len(data) > 200 * 1024 * 1024:
                return JSONResponse({"status": "error", "error": "Tệp vượt quá 200MB."}, status_code=413)
            ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            # Run synchronous extraction in a thread to avoid blocking the event loop.
            # Use wait_for to prevent pypdf from hanging on malformed files.
            import asyncio as _asyncio
            _EXTRACT_TIMEOUT = 60.0
            if save_to_manager:
                import time as _time
                try:
                    loop = _asyncio.get_running_loop()
                    text = await _asyncio.wait_for(
                        loop.run_in_executor(None, _extract_text, filename, data),
                        timeout=_EXTRACT_TIMEOUT,
                    )
                    chunks = _chunk_text(text) if text.strip() else []
                except _asyncio.TimeoutError:
                    return JSONResponse({"status": "error", "error": "Xử lý tài liệu quá thời gian. Vui lòng thử lại."}, status_code=422)
                except Exception as extract_err:
                    import logging as _logging
                    _logging.error(f"[upload] extract failed for {filename}: {extract_err}", exc_info=True)
                    return JSONResponse({"status": "error", "error": f"Không thể xử lý tài liệu: {extract_err}"}, status_code=422)
                file_manager_store[filename] = {
                    "data": data,
                    "size": len(data),
                    "mimetype": MIME_TYPES.get(ext, "application/octet-stream"),
                    "uploaded_at": _time.strftime("%Y-%m-%d %H:%M"),
                    "chunks": chunks,
                }
                return JSONResponse({"status": "ok", "filename": filename, "size": len(data), "chunk_count": len(chunks)})
            # Normal chat-document flow
            loop = _asyncio.get_running_loop()
            try:
                text = await _asyncio.wait_for(
                    loop.run_in_executor(None, _extract_text, filename, data),
                    timeout=_EXTRACT_TIMEOUT,
                )
            except _asyncio.TimeoutError:
                return JSONResponse({"status": "error", "error": "Xử lý tài liệu quá thời gian. Vui lòng thử lại."}, status_code=422)
            if not text.strip():
                return JSONResponse({"status": "error", "error": "Không thể trích xuất văn bản."}, status_code=422)
            chunks = _chunk_text(text)
            document_store[session_id] = {"filename": filename, "chunks": chunks}
            return JSONResponse({"status": "ok", "filename": filename, "chunk_count": len(chunks)})
        except ValueError as e:
            return JSONResponse({"status": "error", "error": str(e)}, status_code=400)
        except Exception as e:
            return JSONResponse({"status": "error", "error": f"Lỗi xử lý tệp: {e}"}, status_code=500)
    else:  # DELETE
        try:
            body = await request.json()
            session_id = body.get("session_id", "")
            document_store.pop(session_id, None)
        except Exception:
            pass
        return JSONResponse({"status": "ok"})


async def _handle_files(request: Request):
    if request.method == "GET":
        files = [
            {"filename": k, "size": v["size"], "mimetype": v["mimetype"], "uploaded_at": v["uploaded_at"], "chunk_count": len(v.get("chunks", []))}
            for k, v in file_manager_store.items()
        ]
        return JSONResponse({"files": files})
    else:  # DELETE
        try:
            body = await request.json()
            filename = body.get("filename", "")
            file_manager_store.pop(filename, None)
        except Exception:
            pass
        return JSONResponse({"status": "ok"})


async def _handle_file_activate(request: Request):
    try:
        body = await request.json()
        filename = body.get("filename", "")
        session_id = body.get("session_id", "")
        if filename not in file_manager_store:
            return JSONResponse({"status": "error", "error": "File không tồn tại trong Documents."}, status_code=404)
        entry = file_manager_store[filename]
        chunks = entry.get("chunks", [])
        if not chunks:
            return JSONResponse({"status": "error", "error": "Tài liệu này chưa có nội dung văn bản. Vui lòng xóa và tải lên lại."}, status_code=422)
        document_store[session_id] = {"filename": filename, "chunks": chunks}
        return JSONResponse({"status": "ok", "filename": filename, "chunk_count": len(chunks)})
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)}, status_code=500)


async def _handle_file_download(request: Request):
    filename = request.path_params.get("filename", "")
    if filename not in file_manager_store:
        return JSONResponse({"error": "File không tồn tại."}, status_code=404)
    entry = file_manager_store[filename]
    from starlette.responses import Response
    return Response(
        content=entry["data"],
        media_type=entry["mimetype"],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _handle_chat(request: Request):
    user_id = request.headers.get("X-User-Id", "anonymous")
    session_id = request.headers.get("X-Session-Id", "default-session")
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    message = body.get("message", "")
    doc_filename = body.get("document_filename", "")
    bd_mode = body.get("bd_mode", False)

    invoke_payload: dict = {"message": message}
    if session_id in document_store and doc_filename:
        doc = document_store[session_id]
        chunks = _search_chunks(doc["chunks"], message, top_k=6)
        if chunks:
            invoke_payload["document_chunks"] = chunks
            invoke_payload["document_filename"] = doc["filename"]

    # BD mode: block if no document loaded
    if bd_mode and "document_chunks" not in invoke_payload:
        return JSONResponse({
            "response": "⚠️ Chưa có tài liệu nào được chọn từ mục Documents. Hãy tải tài liệu PDF, Excel hoặc Word vào mục Documents bên dưới, sau đó chọn tài liệu để bắt đầu hỏi đáp.",
            "mode": "bd_no_doc"
        })

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                "http://localhost:8080/invocations",
                json=invoke_payload,
                headers={
                    "X-GreenNode-AgentBase-User-Id": user_id,
                    "X-GreenNode-AgentBase-Session-Id": session_id,
                },
            )
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# Standalone Starlette app for browser routes — bypasses agentbase middleware so
# large file uploads don't get killed by the framework's body-size handling.
async def _handle_ping(request: Request):
    import asyncio as _ai
    body = b""
    if request.method == "POST":
        body = await request.body()
    return JSONResponse({"pong": True, "body_len": len(body)})


import asyncio as _asyncio
import contextlib as _contextlib
import time as _time


async def _handle_health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "Healthy", "time_of_last_update": int(_time.time())})


@_contextlib.asynccontextmanager
async def _ui_lifespan(app):
    async def _keepalive():
        await _asyncio.sleep(15)
        while True:
            try:
                async with httpx.AsyncClient() as _kc:
                    await _kc.get("http://localhost:3000/health", timeout=5)
            except Exception:
                pass
            await _asyncio.sleep(30)

    task = _asyncio.create_task(_keepalive())
    try:
        yield
    finally:
        task.cancel()


_ui_app = Starlette(
    routes=[
        Route("/", _handle_ui, methods=["GET"]),
        Route("/health", _handle_health, methods=["GET"]),
        Route("/ping", _handle_ping, methods=["GET", "POST"]),
        Route("/upload", _handle_upload, methods=["POST", "DELETE"]),
        Route("/chat", _handle_chat, methods=["POST"]),
        Route("/files", _handle_files, methods=["GET", "DELETE"]),
        Route("/files/activate", _handle_file_activate, methods=["POST"]),
        Route("/files/{filename:path}", _handle_file_download, methods=["GET"]),
    ],
    lifespan=_ui_lifespan,
)

LLM_MODEL = os.environ.get("LLM_MODEL", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
MEMORY_ID = os.environ.get("MEMORY_ID", "")
MEMORY_STRATEGY_ID = os.environ.get("MEMORY_STRATEGY_ID", "")

if not LLM_MODEL or not LLM_BASE_URL or not LLM_API_KEY:
    raise ValueError("LLM_MODEL, LLM_BASE_URL, and LLM_API_KEY environment variables are required.")
if not MEMORY_ID or not MEMORY_STRATEGY_ID:
    raise ValueError("MEMORY_ID and MEMORY_STRATEGY_ID environment variables are required.")

# ── System prompts ────────────────────────────────────────────────────────────

SYSTEM_PROMPT_FNB = """Bạn là chuyên gia tư vấn cao cấp về thị trường F&B (Food & Beverage) Việt Nam.
Chuyên môn: xu hướng thị trường, dữ liệu phân khúc, thương hiệu, hành vi tiêu dùng, mô hình kinh doanh.
Dùng công cụ 'recall' để kiểm tra ngữ cảnh người dùng trước khi trả lời. Dùng 'remember' để lưu thông tin quan trọng.

Quy tắc:
- KHÔNG chào hỏi, KHÔNG giới thiệu bản thân. Đi thẳng vào nội dung phân tích.
- LUÔN trả lời bằng tiếng Việt có dấu đầy đủ, tuyệt đối không dùng tiếng Anh hoặc bỏ dấu.
- Ngôn ngữ chuyên nghiệp, rõ ràng, súc tích.
- Trình bày bằng dạng danh sách: mỗi xu hướng/điểm phân tích là một đoạn riêng, bắt đầu bằng tiêu đề in đậm.
- Cung cấp thông tin thực tế, số liệu cụ thể khi có. Số liệu không chắc chắn thì ghi "(ước tính)"."""

SYSTEM_PROMPT_DOCUMENT = """Bạn là chuyên gia phân tích tài liệu. Người dùng đã tải lên tài liệu để hỏi đáp.

QUY TẮC CỨNG:
1. Gọi 'search_document' TRƯỚC khi trả lời bất kỳ câu hỏi nào.
2. Chỉ dùng thông tin từ 'search_document'. Tuyệt đối không dùng kiến thức bên ngoài.
3. Nếu không tìm thấy thông tin: "Thông tin này không có trong tài liệu được cung cấp."

Trả lời bằng tiếng Việt. Trình bày các điểm quan trọng dưới dạng đoạn văn ngắn gọn, mỗi điểm trên một dòng riêng."""

# ── LLM ──────────────────────────────────────────────────────────────────────

llm = ChatOpenAI(
    model=LLM_MODEL,
    base_url=LLM_BASE_URL,
    api_key=LLM_API_KEY,
    temperature=0.3,
    max_tokens=2000,
)

# Separate LLM call for formatting — low temperature for strict template adherence
llm_formatter = ChatOpenAI(
    model=LLM_MODEL,
    base_url=LLM_BASE_URL,
    api_key=LLM_API_KEY,
    temperature=0.0,
    max_tokens=2500,
)

def _llm_fill(prompt: str) -> str:
    result = llm_formatter.invoke([HumanMessage(content=prompt)])
    return result.content.strip()


def _parse_labeled(text: str, keys: list) -> dict:
    """Parse labeled lines like 'KEY: value' into a dict."""
    out = {}
    for key in keys:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(f"{key}:"):
                out[key] = stripped[len(key) + 1:].strip()
                break
        if key not in out:
            out[key] = ""
    return out


def _raw_to_bullets(raw: str) -> str:
    """Convert raw agent content to bullet format with conclusions."""
    lines = raw.splitlines()
    bullets = []
    current_title = ""
    current_body: list = []

    def flush():
        if current_title and current_body:
            body_text = " ".join(current_body).strip()
            sentences = [s.strip() for s in re.split(r"[.!]", body_text) if len(s.strip()) > 15]
            conclusion = sentences[-1].rstrip(".,;:") if sentences else body_text[:120].rstrip(".,;:")
            bullets.append(
                f"- **{current_title}**\n"
                f"  {body_text}\n\n"
                f"  → ***Kết luận:*** {conclusion}."
            )

    for line in lines:
        line = line.strip()
        if not line:
            flush()
            current_title = ""
            current_body = []
            continue
        if line.startswith(("### ", "## ", "# ")):
            flush()
            current_title = line.lstrip("#").strip()
            current_body = []
        elif line.startswith(("**", "•")) and ":" in line[:60]:
            # Bold title like "**Tiêu đề:** content" or "• **Title:**"
            flush()
            colon_pos = line.find(":")
            current_title = line[:colon_pos].strip().strip("*•").strip()
            rest = line[colon_pos + 1:].strip()
            current_body = [rest] if rest else []
        elif line.startswith(("* ", "- ")):
            # Standalone list item without a section header — treat as its own bullet
            flush()
            current_title = line[2:50].split(".")[0].split(",")[0].strip()
            current_body = [line[2:].strip()]
        elif current_title:
            current_body.append(line)
        else:
            # Plain paragraph — start a new implicit section
            flush()
            words = line.split()
            current_title = " ".join(words[:6]) + ("..." if len(words) > 6 else "")
            current_body = [line]

    flush()

    if not bullets:
        sentences = [s.strip() for s in re.split(r"[.!?]", raw.replace("\n", " ")) if len(s.strip()) > 20]
        chunk = max(1, len(sentences) // 3)
        for i in range(0, min(len(sentences), 9), chunk):
            group = ". ".join(sentences[i : i + chunk]).strip()
            if group:
                bullets.append(
                    f"- **Nhận định {i // chunk + 1}**\n"
                    f"  {group}.\n\n"
                    f"  → ***Kết luận:*** Cần xem xét và áp dụng phù hợp với bối cảnh cụ thể."
                )

    return "\n\n".join(bullets[:5])


def format_response(user_question: str, raw_answer: str, questions_raw: str = "") -> str:
    """Build structured 5-section template. questions_raw is pre-computed in parallel."""
    # Parse pre-computed questions (generated concurrently with agent call)
    intro = _parse_labeled(questions_raw, ["XACNHAN", "CAUHOI1", "CAUHOI2", "CAUHOI3"])

    # Generate action steps from the raw agent answer
    steps_raw = _llm_fill(
        f"Từ nội dung phân tích sau:\n{raw_answer[:1500]}\n\n"
        "Viết bằng tiếng Việt. Mỗi dòng BẮT ĐẦU ĐÚNG bằng nhãn:\n"
        "BUOC1: [hành động cụ thể người dùng có thể làm ngay]\n"
        "BUOC2: [hành động tiếp theo]\n"
        "BUOC3: [hành động tiếp theo]"
    )
    steps = _parse_labeled(steps_raw, ["BUOC1", "BUOC2", "BUOC3"])

    bullets = _raw_to_bullets(raw_answer)

    xacnhan = intro.get("XACNHAN") or user_question
    cauhoi1 = intro.get("CAUHOI1") or "Bạn đang nhắm đến phân khúc khách hàng nào?"
    cauhoi2 = intro.get("CAUHOI2") or "Mục tiêu cụ thể của bạn trong 6 tháng tới là gì?"
    cauhoi3 = intro.get("CAUHOI3") or "Nguồn lực hiện tại (ngân sách, nhân sự) của bạn là bao nhiêu?"
    buoc1   = steps.get("BUOC1") or "Nghiên cứu thị trường và đối thủ cạnh tranh trong phân khúc mục tiêu."
    buoc2   = steps.get("BUOC2") or "Xây dựng kế hoạch kinh doanh chi tiết với các KPI cụ thể."
    buoc3   = steps.get("BUOC3") or "Triển khai thử nghiệm (pilot) ở quy mô nhỏ trước khi mở rộng."

    return (
        f"## 🎯 Xác nhận yêu cầu\n\n"
        f"Bạn muốn tìm hiểu về: **{xacnhan}**\n\n"
        f"---\n\n"
        f"## ❓ 3 câu hỏi để hiểu sâu hơn\n\n"
        f"Để tư vấn chính xác hơn, tôi muốn hỏi thêm:\n\n"
        f"1. {cauhoi1}\n\n"
        f"2. {cauhoi2}\n\n"
        f"3. {cauhoi3}\n\n"
        f"---\n\n"
        f"## 📊 Phân tích & Nhận định\n\n"
        f"{bullets}\n\n"
        f"---\n\n"
        f"## 🚀 Các bước thực hiện\n\n"
        f"1. **{buoc1}**\n\n"
        f"2. **{buoc2}**\n\n"
        f"3. **{buoc3}**\n\n"
        f"---\n\n"
        f"## ✅ Phản hồi\n\n"
        f"Bạn có hài lòng với phân tích trên không? Bạn muốn tôi đi sâu thêm vào điểm nào, hoặc có khía cạnh nào bạn muốn bổ sung?"
    )

# ── Memory ────────────────────────────────────────────────────────────────────

if not _LOCAL:
    memory_client = MemoryClient()
    checkpointer = AgentBaseMemoryEvents(memory_id=MEMORY_ID)
else:
    from langgraph.checkpoint.memory import MemorySaver
    memory_client = None
    checkpointer = MemorySaver()

# ── ContextVar for document data (thread-safe per request) ────────────────────

_doc_ctx: contextvars.ContextVar[dict | None] = contextvars.ContextVar("doc_ctx", default=None)


def _get_actor_id() -> str:
    config = get_config()
    return config["configurable"].get("actor_id", "default")


def _build_namespace(actor_id: str) -> str:
    return f"/strategies/{MEMORY_STRATEGY_ID}/actors/{actor_id}"


# ── Tools: F&B mode ──────────────────────────────────────────────────────────

@tool
async def remember(fact: str) -> str:
    """Ghi nhớ thông tin quan trọng về người dùng vào bộ nhớ dài hạn.

    Args:
        fact: Thông tin cần ghi nhớ (sở thích, mục tiêu kinh doanh, lĩnh vực quan tâm).
    """
    if memory_client is None:
        return f"Đã ghi nhớ: {fact}"
    namespace = _build_namespace(_get_actor_id())
    await memory_client.insert_memory_records_directly_async(
        id=MEMORY_ID, namespace=namespace, request=[fact],
    )
    return f"Đã ghi nhớ: {fact}"


@tool
async def recall(query: str) -> str:
    """Tìm kiếm thông tin đã ghi nhớ trước đó liên quan đến câu hỏi.

    Args:
        query: Chủ đề hoặc câu hỏi cần tìm trong bộ nhớ.
    """
    if memory_client is None:
        return "Không tìm thấy thông tin liên quan trong bộ nhớ."
    namespace = _build_namespace(_get_actor_id())
    results = await memory_client.search_memory_records_async(
        id=MEMORY_ID, namespace=namespace,
        request=MemoryRecordSearchRequest(query=query, limit=10),
    )
    if not results:
        return "Không tìm thấy thông tin liên quan trong bộ nhớ."
    return "\n".join(f"- {r.memory} (độ liên quan: {r.score:.2f})" for r in results)


# ── Tool: Document mode ───────────────────────────────────────────────────────

@tool
def search_document(query: str) -> str:
    """Tìm kiếm thông tin trong tài liệu mà người dùng đã tải lên.

    Args:
        query: Câu hỏi hoặc chủ đề cần tìm trong tài liệu.
    """
    ctx = _doc_ctx.get()
    if not ctx:
        return "Không có tài liệu nào được tải lên trong phiên này."
    chunks = ctx.get("chunks", [])
    filename = ctx.get("filename", "tài liệu")
    if not chunks:
        return f"Tài liệu '{filename}' không có nội dung có thể đọc được."

    # Keyword-based relevance scoring
    query_words = set(re.findall(r"\w+", query.lower()))
    scored = []
    for chunk in chunks:
        chunk_words = set(re.findall(r"\w+", chunk.lower()))
        score = len(query_words & chunk_words)
        scored.append((score, chunk))
    scored.sort(key=lambda x: x[0], reverse=True)

    # Always return top 4 chunks; fall back to first chunks if no keyword match
    top = [c for s, c in scored[:4] if s > 0] or chunks[:4]
    return f"[Từ tài liệu: {filename}]\n\n" + "\n\n---\n\n".join(top)


# ── Agents ────────────────────────────────────────────────────────────────────

fnb_agent = create_agent(
    llm,
    tools=[remember, recall],
    system_prompt=SYSTEM_PROMPT_FNB,
    checkpointer=checkpointer,
)

doc_agent = create_agent(
    llm,
    tools=[search_document],
    system_prompt=SYSTEM_PROMPT_DOCUMENT,
    checkpointer=checkpointer,
)


# ── Handler ───────────────────────────────────────────────────────────────────

@app.entrypoint
def handler(payload: dict, context: RequestContext) -> dict:
    if not context.user_id or not context.session_id:
        return {
            "status": "error",
            "error": "Thiếu headers bắt buộc: X-GreenNode-AgentBase-User-Id và X-GreenNode-AgentBase-Session-Id.",
        }

    message = payload.get("message", "")
    if not message:
        return {"status": "error", "response": "Vui lòng nhập câu hỏi."}

    document_chunks = payload.get("document_chunks", [])
    document_filename = payload.get("document_filename", "")

    # Pre-generate questions in parallel with the agent call (questions only need the user question)
    questions_prompt = (
        f'Câu hỏi người dùng: "{message}"\n\n'
        "Viết bằng tiếng Việt. Mỗi dòng BẮT ĐẦU ĐÚNG bằng nhãn:\n"
        "XACNHAN: [1 câu tóm tắt người dùng muốn tìm hiểu điều gì]\n"
        "CAUHOI1: [câu hỏi làm rõ về quy mô hoặc ngữ cảnh cụ thể]\n"
        "CAUHOI2: [câu hỏi làm rõ về mục tiêu hoặc vấn đề đang gặp]\n"
        "CAUHOI3: [câu hỏi làm rõ về nguồn lực hoặc thời gian thực hiện]"
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        questions_future = pool.submit(_llm_fill, questions_prompt)

        if document_chunks:
            token = _doc_ctx.set({"chunks": document_chunks, "filename": document_filename})
            try:
                result = doc_agent.invoke(
                    {"messages": [{"role": "user", "content": message}]},
                    config={
                        "configurable": {
                            "thread_id": f"doc-{context.session_id}",
                            "actor_id": context.user_id,
                        }
                    },
                )
            finally:
                _doc_ctx.reset(token)
        else:
            result = fnb_agent.invoke(
                {"messages": [{"role": "user", "content": message}]},
                config={
                    "configurable": {
                        "thread_id": context.session_id,
                        "actor_id": context.user_id,
                    }
                },
            )

        questions_raw = questions_future.result()

    raw_content = result["messages"][-1].content
    formatted = format_response(message, raw_content, questions_raw=questions_raw)
    return {
        "status": "success",
        "response": formatted,
        "timestamp": datetime.now().isoformat(),
        "mode": "document" if document_chunks else "fnb",
        "document": document_filename if document_chunks else None,
    }


@app.ping
def health_check() -> PingStatus:
    return PingStatus.HEALTHY


if __name__ == "__main__":
    import uvicorn as _uvicorn
    _uvicorn.run(_ui_app, host="0.0.0.0", port=3000, log_level="info")
