import { defineStore } from 'pinia'
import { ApiError, setMemoryToken } from '@/api/http'
import { authApi, type WorkstationConfig } from '@/api/auth'
import { realtimeApi } from '@/api/realtime'
import { useRealtimeStore } from '@/stores/realtime'
import { usePatientContextStore } from '@/stores/patientContext'
import { ROLE_LABELS, isRoleCode, type RoleCode } from '@/router/access'

export interface SessionUser {
  id: string
  username: string
  display_name: string
  role: RoleCode
  role_display: string
  department_id: string | null
  license_no: string
  permissions: string[]
}

export interface TerminalSession {
  sessionId: string
  sseTicket: string
  terminalCode: string
  terminalType: string
  activeRole: string
  departmentCode: string
  expiresAt: string
  ttlSeconds: number
}

const TERMINAL_FALLBACKS: Partial<Record<RoleCode, string>> = {
  sec_auditor: 'ADMIN-01',
  researcher: 'ADMIN-01',
}
const WORKSTATION_ID_KEY = 'dawn_workstation_instance_id'
let memoryWorkstationId = ''

function randomHex(bytes: number): string {
  const values = new Uint8Array(bytes)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(values)
  } else {
    for (let index = 0; index < values.length; index += 1) values[index] = Math.floor(Math.random() * 256)
  }
  return Array.from(values, (value) => value.toString(16).padStart(2, '0')).join('')
}

function workstationInstanceId(): string {
  try {
    const existing = window.sessionStorage.getItem(WORKSTATION_ID_KEY)
    if (existing && /^[0-9a-f]{16,32}$/i.test(existing)) return existing.toLowerCase()
    const created = randomHex(12)
    window.sessionStorage.setItem(WORKSTATION_ID_KEY, created)
    return created
  } catch {
    if (!memoryWorkstationId) memoryWorkstationId = randomHex(12)
    return memoryWorkstationId
  }
}

function stableFingerprint(value: string): string {
  let h1 = 0x811c9dc5
  let h2 = 0x9e3779b9
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index)
    h1 = Math.imul(h1 ^ code, 0x01000193) >>> 0
    h2 = Math.imul(h2 ^ code, 0x85ebca6b) >>> 0
  }
  return `${h1.toString(16).padStart(8, '0')}${h2.toString(16).padStart(8, '0')}`
}

function workstationIdentity(baseCode: string, role: RoleCode, username: string) {
  const instance = workstationInstanceId()
  const fingerprint = stableFingerprint(`${instance}|${role}|${username}`)
  const prefix = baseCode.slice(0, 64 - 4 - fingerprint.length)
  return {
    terminalCode: `${prefix}-WS-${fingerprint}`,
    deviceFingerprint: `web:${role}:${username.slice(0, 24)}:${fingerprint}`,
  }
}

export const useSessionStore = defineStore('session', {
  state: () => ({
    accessToken: null as string | null,
    refreshToken: null as string | null,
    user: null as SessionUser | null,
    workstationConfig: null as WorkstationConfig | null,
    terminalSession: null as TerminalSession | null,
    locked: false,
  }),
  getters: {
    isAuthenticated(state): boolean {
      return Boolean(state.accessToken && state.user && state.workstationConfig)
    },
    role(state): RoleCode | null {
      return state.user?.role ?? null
    },
    permissions(state): string[] {
      return state.workstationConfig?.permissions ?? []
    },
    allowedRoutes(state): string[] {
      return state.workstationConfig?.routes ?? []
    },
    homeRoute(state): string {
      return state.workstationConfig?.home_route ?? '/login'
    },
    roleLabel(state): string {
      if (!state.user) return ''
      return state.user.role_display || ROLE_LABELS[state.user.role] || state.user.role
    },
    hasPermission(state) {
      return (permission: string): boolean => {
        return Boolean(state.workstationConfig?.permissions.includes(permission))
      }
    },
  },
  actions: {
    clearSession() {
      setMemoryToken(null)
      useRealtimeStore().stop(true)
      usePatientContextStore().clearContext()
      this.accessToken = null
      this.refreshToken = null
      this.user = null
      this.workstationConfig = null
      this.terminalSession = null
      this.locked = false
    },

    async createTerminalSession(role: RoleCode, config: WorkstationConfig): Promise<TerminalSession> {
      const primary = config.default_terminal_code
      const fallback = TERMINAL_FALLBACKS[role]
      const bases = fallback && fallback !== primary ? [primary, fallback] : [primary]
      const username = this.user?.username || 'unknown'
      let lastError: unknown = null
      for (const baseCode of bases) {
        const identity = workstationIdentity(baseCode, role, username)
        try {
          const ticket = await realtimeApi.createSession({
            terminal_code: identity.terminalCode,
            device_fingerprint: identity.deviceFingerprint,
          })
          return {
            sessionId: ticket.session_id,
            sseTicket: ticket.sse_ticket,
            terminalCode: ticket.terminal_code,
            terminalType: ticket.terminal_type,
            activeRole: ticket.active_role,
            departmentCode: ticket.department_code || '',
            expiresAt: ticket.expires_at,
            ttlSeconds: ticket.ttl_seconds,
          }
        } catch (err) {
          lastError = err
          if (!(err instanceof ApiError) || err.status !== 404) throw err
        }
      }
      throw lastError instanceof Error ? lastError : new Error('终端会话创建失败')
    },

    startRealtime(session: TerminalSession, role: RoleCode, canReadCritical: boolean) {
      const realtime = useRealtimeStore()
      realtime.start({
        sessionId: session.sessionId,
        sseTicket: session.sseTicket,
        terminalCode: session.terminalCode,
        role,
        canReadCritical,
      })
    },

    async establishRealtime() {
      if (!this.user || !this.workstationConfig || !this.accessToken) return
      const terminal = await this.createTerminalSession(this.user.role, this.workstationConfig)
      this.terminalSession = terminal
      this.startRealtime(terminal, this.user.role, this.hasPermission('critical_value.read'))
    },

    async ensureRealtime() {
      if (!this.isAuthenticated || !this.user) return
      const realtime = useRealtimeStore()
      if (realtime.active) return
      if (this.terminalSession) {
        this.startRealtime(this.terminalSession, this.user.role, this.hasPermission('critical_value.read'))
        return
      }
      await this.establishRealtime()
    },

    async login(username: string, password: string) {
      this.clearSession()
      const tokens = await authApi.login({ username: username.trim(), password })
      if (!tokens.access_token) throw new Error('登录响应缺少访问令牌')
      setMemoryToken(tokens.access_token)
      this.accessToken = tokens.access_token
      this.refreshToken = tokens.refresh_token
      this.workstationConfig = tokens.workstation
      if (!isRoleCode(tokens.role)) {
        this.clearSession()
        throw new Error(`未登记的岗位角色：${tokens.role}`)
      }
      this.user = {
        id: tokens.user_id,
        username: tokens.username,
        display_name: tokens.username,
        role: tokens.role,
        role_display: ROLE_LABELS[tokens.role],
        department_id: null,
        license_no: '',
        permissions: tokens.workstation.permissions,
      }
      try {
        const me = await authApi.me()
        if (!isRoleCode(me.role)) throw new Error(`未登记的岗位角色：${me.role}`)
        this.workstationConfig = me.workstation ?? tokens.workstation
        this.user = {
          id: me.id,
          username: me.username,
          display_name: me.display_name,
          role: me.role,
          role_display: me.role_display || ROLE_LABELS[me.role],
          department_id: me.department_id,
          license_no: me.license_no || '',
          permissions: this.workstationConfig.permissions,
        }
        await this.establishRealtime()
      } catch (err) {
        this.clearSession()
        throw err
      }
    },

    async logout() {
      try {
        if (this.accessToken) await authApi.logout()
      } catch {
      } finally {
        this.clearSession()
      }
    },
  },
})
