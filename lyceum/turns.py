"""一轮答疑的提交凭据。只保存摘要和行号，不复制题目、图片、模型回答。"""
import hashlib
import json
import re
import threading
from contextlib import contextmanager


class Conflict(Exception):
    pass


class ActiveTurns:
    """只在准入和退出时互斥。不同会话的模型请求可以同时进行。"""
    def __init__(self):
        self.lock = threading.Lock()
        self.running = {}
        self.maintenance = False

    @contextmanager
    def replace_data(self):
        with self.lock:
            if self.running or self.maintenance:
                raise Conflict('有答疑或数据操作正在进行，请稍后再试。')
            self.maintenance = True
        try:
            yield
        finally:
            with self.lock:
                self.maintenance = False

    @contextmanager
    def admit(self, db, turn, state_keys):
        with self.lock:
            if self.maintenance or (turn.key and turn.key in self.running.values()):
                raise Conflict('正在处理，请稍后重试。')
            saved = turn.replay(db, state_keys)
            sid = saved['session_id'] if saved else turn.sid
            if sid in self.running:
                raise Conflict('这段对话还在回复中，请稍后重试。')
            if not sid:
                sid = db.new_session(turn.text[:30])
            elif not saved and not db.q('SELECT 1 FROM sessions WHERE id=?', (sid,), one=True):
                raise Conflict('会话不存在，请重新开始对话。')
            self.running[sid] = turn.key
        try:
            yield sid, saved
        finally:
            with self.lock:
                del self.running[sid]


class Turn:
    def __init__(self, body):
        self.text = (body.get('message') or '')[:4000]
        self.image = body.get('image')
        self.action = body.get('action') if body.get('action') in ('hint', 'stuck', 'full') else None
        if not self.text and not self.image and not self.action:
            raise ValueError('说点什么吧')
        sid = body.get('session_id')
        if sid and (not isinstance(sid, (str, int)) or not re.fullmatch(r'[0-9]{1,18}', str(sid))):
            raise ValueError('会话编号格式不正确')
        self.sid = int(sid or 0)
        rid = body.get('request_id')
        self.key = self.digest = None
        if rid is not None:
            if not isinstance(rid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', rid):
                raise ValueError('请求编号格式不正确')
            self.key = 'chat:' + rid
            fields = [body.get(k) for k in ('session_id', 'message', 'image', 'action')]
            raw = json.dumps(fields, ensure_ascii=False, separators=(',', ':'))
            self.digest = hashlib.sha256(raw.encode()).hexdigest()

    def record(self, db, sid, user_id, reply_id):
        if self.key:
            value = json.dumps([self.digest, sid, user_id, reply_id])
            db.x('INSERT INTO meta (key, value) VALUES (?, ?)', (self.key, value))

    def replay(self, db, state_keys):
        if not self.key:
            return None
        row = db.q('SELECT value FROM meta WHERE key=?', (self.key,), one=True)
        if not row:
            return None
        digest, sid, user_id, mid = json.loads(row['value'])
        if digest != self.digest:
            raise Conflict('请求编号已用于不同内容，请重新发送。')
        # 后续有新消息时不能把旧状态送回前端，否则提示级别与授权显示会倒退。
        session = db.get_session(sid)
        pair = db.q('SELECT id, role, content, image, meta FROM messages WHERE session_id=? '
                    'ORDER BY id DESC LIMIT 2', (sid,))
        if not session or [(m['id'], m['role']) for m in pair] != [(mid, 'assistant'), (user_id, 'user')]:
            raise Conflict('这轮已保存，会话已有更新，请重新打开会话。')
        reply, user = pair
        meta = json.loads(reply['meta'])
        state = session['state']
        return dict(session_id=sid, message_id=mid, reply=reply['content'], meta=meta,
                    state={k: state.get(k) for k in state_keys}, strategy=meta.get('strategy'),
                    image=user['image'], user_text=user['content'], problem=state.get('problem'))
