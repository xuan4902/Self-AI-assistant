// stores/sessions.js — 服务端会话：列表与消息都来自 /api/conversations。
// 浏览器只保留 currentId 作为“当前打开哪个会话”，不再保存对话内容。
import { defineStore } from 'pinia'
import { fetchJSON } from '../api/client'

const CURRENT_KEY = 'agi_current_conversation'

function toView(message) {
  // 服务端 role 只有 user/assistant/system，前端沿用 user/ai 两种气泡。
  if (message.role === 'user') return { role: 'user', text: message.content }
  return {
    role: 'ai', mode: message.mode || 'chat', steps: [], memory: '', toolCall: null,
    ragResults: null, answer: message.content, interrupted: false, sandbox: '', streaming: false,
  }
}

export const useSessions = defineStore('sessions', {
  state: () => ({
    sessions: [],
    currentId: localStorage.getItem(CURRENT_KEY) || null,
    msgs: [],
    loading: false,
  }),
  getters: {
    current: (s) => s.sessions.find(x => x.id === s.currentId) || null,
    messages: (s) => s.msgs,
  },
  actions: {
    async load() {
      // 首次进入或登录后拉取会话列表；失败时保持空列表而不是伪造本地记录。
      try {
        const data = await fetchJSON('/api/conversations?limit=50')
        this.sessions = (data.items || []).map(row => ({
          id: row.id,
          title: row.title || '新对话',
          messages: [],
          ts: new Date(row.updated_at || row.created_at || Date.now()).getTime(),
          count: row.message_count || 0,
          preview: row.last_message || '',
        }))
        if (this.currentId && !this.sessions.some(s => s.id === this.currentId)) this.currentId = null
        if (!this.currentId && this.sessions.length) this.currentId = this.sessions[0].id
        if (this.currentId) await this.loadMessages(this.currentId)
      } catch { this.sessions = [] }
    },
    async loadMessages(id) {
      // 只取最近 30 条；更早的消息由后端 before_id 翻页能力支撑。
      const data = await fetchJSON(`/api/conversations/${id}?limit=30`)
      this.msgs = (data.messages || []).map(toView)
    },
    async newSession() {
      const data = await fetchJSON('/api/conversations', { method: 'POST', body: '{}' })
      const row = { id: data.id, title: data.title || '新对话', messages: [], ts: Date.now(), count: 0, preview: '' }
      this.sessions.unshift(row)
      this.currentId = data.id
      this.msgs = []
      localStorage.setItem(CURRENT_KEY, data.id)
      return data.id
    },
    async switchSession(id) {
      this.currentId = id
      localStorage.setItem(CURRENT_KEY, id)
      try { await this.loadMessages(id) } catch { this.msgs = [] }
    },
    async deleteSession(id) {
      await fetchJSON(`/api/conversations/${id}`, { method: 'DELETE' })
      this.sessions = this.sessions.filter(s => s.id !== id)
      if (this.currentId === id) {
        this.currentId = this.sessions[0]?.id || null
        this.msgs = []
        if (this.currentId) await this.loadMessages(this.currentId)
        else localStorage.removeItem(CURRENT_KEY)
      }
    },
    // 追加一条消息到当前视图；持久化由后端在流式完成时统一写入。
    addMessage(sessionId, msg) {
      if (sessionId !== this.currentId) return null
      this.msgs.push(msg)
      return this.msgs[this.msgs.length - 1]
    },
    // 本轮结束后刷新列表摘要（标题和最后一条消息由服务端生成）。
    async refresh() {
      try {
        const data = await fetchJSON('/api/conversations?limit=50')
        this.sessions = (data.items || []).map(row => ({
          id: row.id, title: row.title || '新对话', messages: [],
          ts: new Date(row.updated_at || row.created_at || Date.now()).getTime(),
          count: row.message_count || 0, preview: row.last_message || '',
        }))
      } catch { /* 列表刷新失败不影响当前对话 */ }
    },
    reset() {
      this.sessions = []
      this.currentId = null
      this.msgs = []
      localStorage.removeItem(CURRENT_KEY)
    },
  },
})
