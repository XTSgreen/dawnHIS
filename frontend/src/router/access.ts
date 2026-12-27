export const ROLE_CODES = [
  'sys_admin',
  'sec_auditor',
  'front_desk',
  'outpatient_doc',
  'inpatient_doc',
  'nurse',
  'pharmacist',
  'technician',
  'ops_director',
  'researcher',
] as const

export type RoleCode = (typeof ROLE_CODES)[number]

export const ROLE_LABELS: Record<RoleCode, string> = {
  sys_admin: '系统管理员',
  sec_auditor: '安全审计员',
  front_desk: '前台收费',
  outpatient_doc: '门诊医生',
  inpatient_doc: '住院医生',
  nurse: '护士',
  pharmacist: '药师',
  technician: '医技',
  ops_director: '运营总监',
  researcher: '科研人员',
}

export const ROUTE_LABELS: Record<string, string> = {
  '/sys-admin/home': '管理概览',
  '/sys-admin/users': '用户与角色',
  '/sys-admin/terminals': '终端管理',
  '/security-audit/home': '审计概览',
  '/security-audit/audit': '审计核验',
  '/security-audit/chain': '哈希链',
  '/cashier/home': '收费概览',
  '/cashier/registration': '建档挂号',
  '/cashier/settlement': '收费结算',
  '/opd/home': '门诊概览',
  '/opd/clinic': '候诊接诊',
  '/opd/notes': '病历签署',
  '/opd/orders': '医嘱与危急值',
  '/ipd/home': '住院概览',
  '/ipd/wards': '病区床位',
  '/ipd/notes': '病历与会诊',
  '/ipd/orders': '住院医嘱与离院',
  '/nurse/home': '护理概览',
  '/nurse/tasks': '护理任务',
  '/nurse/medication': '给药与双签',
  '/pharmacy/home': '药房概览',
  '/pharmacy/review': '处方审方',
  '/pharmacy/dispense': '发药与退药',
  '/diagnostics/home': '医技概览',
  '/diagnostics/lis': '检验工作台',
  '/diagnostics/pacs': '影像工作台',
  '/operations/home': '运营概览',
  '/operations/tasks': '任务与巡检',
  '/operations/sla': '排班与 SLA',
  '/research/home': '科研概览',
  '/research/cohorts': '队列构建',
  '/research/timeline': '导出与令牌',
}

export function isRoleCode(value: unknown): value is RoleCode {
  return typeof value === 'string' && (ROLE_CODES as readonly string[]).includes(value)
}

export function sanitizeInternalPath(raw: unknown): string | null {
  if (typeof raw !== 'string') return null
  const value = raw.trim()
  if (!value.startsWith('/') || value.startsWith('//')) return null
  if (value.includes('\\') || value.includes('://')) return null
  if (value.length > 512) return null
  return value
}
