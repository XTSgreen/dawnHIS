import { apiGet, apiPost } from './http'

export interface WorkstationConfig {
  role: string
  display_name: string
  config_version: number
  home_route: string
  workstation_type: string
  menus: string[]
  routes: string[]
  permissions: string[]
  allowed_terminal_types: string[]
  default_terminal_code: string
  license_required: boolean
  dashboard: string
}

export interface LoginResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  user_id: string
  username: string
  role: string
  token_version: number
  workstation: WorkstationConfig
}

export interface MeResponse {
  id: string
  username: string
  staff_no: string
  display_name: string
  role: string
  role_display: string
  department_id: string | null
  license_no: string
  assigned_store_codes: string[]
  is_active: boolean
  is_demo_account: boolean
  token_version: number
  must_change_password: boolean
  workstation: WorkstationConfig
}

export interface DemoAccount {
  username: string
  role: string
  display_name: string
  is_active: boolean
  is_demo_account: boolean
  demo_password: string
}

export interface KernelStaffRow {
  id: string
  username: string
  display_name: string
  role: string
  department_code: string
  is_active: boolean
  license_no: string
}

export interface KernelStaffListResult {
  count: number
  limit: number
  offset: number
  items: KernelStaffRow[]
}

export const authApi = {
  login(payload: { username: string; password: string }): Promise<LoginResponse> {
    return apiPost<LoginResponse>('/api/v3/auth/login', payload)
  },
  me(): Promise<MeResponse> {
    return apiGet<MeResponse>('/api/v3/auth/me')
  },
  logout(): Promise<{ status: string }> {
    return apiPost<{ status: string }>('/api/v3/auth/logout')
  },
  refresh(refreshToken: string): Promise<LoginResponse> {
    return apiPost<LoginResponse>('/api/v3/auth/refresh', { refresh_token: refreshToken })
  },
  workstationConfig(role: string): Promise<WorkstationConfig> {
    return apiGet<WorkstationConfig>(`/api/v3/kernel/workstations/${encodeURIComponent(role)}`)
  },
  demoAccounts(): Promise<{ demo_mode: boolean; accounts: DemoAccount[] }> {
    return apiGet<{ demo_mode: boolean; accounts: DemoAccount[] }>('/api/v3/auth/demo-accounts')
  },
  staffList(params: Record<string, unknown> = {}): Promise<KernelStaffListResult> {
    return apiGet<KernelStaffListResult>('/api/v3/kernel/staff', { params })
  },
}
