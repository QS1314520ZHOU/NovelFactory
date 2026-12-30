import axios, { type AxiosRequestConfig } from 'axios'

/** silent=true 时拦截器不弹窗（轮询请求用，避免失败时反复弹窗） */
export interface RequestConfig extends AxiosRequestConfig {
  silent?: boolean
}

const recentErrors = new Map<string, number>()
function showErrorOnce(msg: string) {
  const nowMs = Date.now()
  const last = recentErrors.get(msg) || 0
  if (nowMs - last < 3000) return // 同消息 3 秒内只弹一次
  recentErrors.set(msg, nowMs)
  if (recentErrors.size > 50) {
    for (const [k, v] of recentErrors) if (nowMs - v > 3000) recentErrors.delete(k)
  }
  ElMessage.error(msg)
}
import { ElMessage } from 'element-plus'

/** 统一响应包装：成功 {"success":true,"message":"ok","data":...}；失败为 FastAPI 标准 {"detail": ...} */
export interface ApiError {
  status: number
  detail: string
}

const instance = axios.create({
  baseURL: '',
  // 能力探测为多次串行模型请求（单次探测超时 30 秒），前端超时须留足余量
  timeout: 300000,
})

export const API_TOKEN_KEY = 'nf_api_token'

export function getApiToken(): string {
  try {
    return localStorage.getItem(API_TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

export function setApiToken(token: string): boolean {
  try {
    if (token) localStorage.setItem(API_TOKEN_KEY, token)
    else localStorage.removeItem(API_TOKEN_KEY)
    return getApiToken() === token
  } catch {
    return false
  }
}

// 写请求必须带自定义头（防跨站驱动本地 API）；后端设置 NF_API_TOKEN 时带令牌
instance.interceptors.request.use((cfg) => {
  cfg.headers.set('X-NovelFactory-Client', 'web')
  const token = getApiToken()
  if (token) cfg.headers.set('X-API-Token', token)
  return cfg
})

function formatDetail(detail: any): string {
  if (detail == null) return ''
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail
      .map((i: any) => {
        const loc = Array.isArray(i?.loc) ? i.loc.join('.') : ''
        return loc ? `${loc}: ${i?.msg ?? ''}` : (i?.msg ?? JSON.stringify(i))
      })
      .join('；')
  }
  if (typeof detail === 'object') return detail.message || JSON.stringify(detail)
  return String(detail)
}

/**
 * 兼容归一化：后端 utils.serialize() 会把文档的 `_id` 转成 `id`。
 * 这里在返回前为含有字符串 `id` 且没有 `_id` 的对象补一个 `_id` 别名，
 * 使前端可以统一使用 `._id` 访问主键。
 */
function aliasId(data: any, depth = 0): any {
  if (!data || typeof data !== 'object' || depth > 8) return data
  if (Array.isArray(data)) {
    for (const item of data) aliasId(item, depth + 1)
    return data
  }
  if (typeof data.id === 'string' && data._id === undefined) {
    data._id = data.id
  }
  for (const k of Object.keys(data)) {
    if (k === 'id' || k === '_id') continue
    aliasId(data[k], depth + 1)
  }
  return data
}

instance.interceptors.response.use(
  (res) => {
    // 下载 blob 时直接返回原始数据
    if ((res.config as any).responseType === 'blob') return res.data
    return aliasId(res.data?.data)
  },
  async (err) => {
    const resp = err?.response
    const data = resp?.data
    let msg = ''
    if (data && typeof data !== 'string' && !(data instanceof Blob)) {
      msg = formatDetail(data.detail) || data.message || ''
    } else if (data instanceof Blob) {
      try {
        const parsed = JSON.parse(await data.text())
        msg = formatDetail(parsed.detail) || parsed.message || ''
      } catch {
        msg = ''
      }
    }
    if (!msg) {
      if (err?.code === 'ECONNABORTED') msg = '请求超时，请稍后重试'
      else if (!resp) msg = '无法连接服务器，请确认后端已启动'
      else if (resp.status === 401) msg = 'API 令牌不正确或未设置，请在系统配置页填写令牌'
      else msg = `请求失败（HTTP ${resp.status}）`
    }
    if (!(err?.config as RequestConfig | undefined)?.silent) showErrorOnce(msg)
    return Promise.reject(err)
  },
)

export function get<T = any>(url: string, params?: Record<string, any>, config?: RequestConfig): Promise<T> {
  return instance.get(url, { params, ...config }) as Promise<T>
}

export function post<T = any>(url: string, data?: any, config?: RequestConfig): Promise<T> {
  return instance.post(url, data, config) as Promise<T>
}

export function put<T = any>(url: string, data?: any, config?: RequestConfig): Promise<T> {
  return instance.put(url, data, config) as Promise<T>
}

export function del<T = any>(url: string, config?: RequestConfig): Promise<T> {
  return instance.delete(url, config) as Promise<T>
}

/** 文件下载（blob），成功返回是否触发浏览器下载 */
export async function downloadBlob(
  url: string,
  params?: Record<string, any>,
  filename?: string,
): Promise<boolean> {
  try {
    const data: Blob = await instance.get(url, { params, responseType: 'blob' })
    const objectUrl = URL.createObjectURL(data)
    const a = document.createElement('a')
    a.href = objectUrl
    a.download = filename || url.split('/').pop() || 'download'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(objectUrl)
    return true
  } catch (e) {
    return false
  }
}

export default instance
