import { get, post } from './api'

/**
 * 重试失败章节：找到该项目下该章对应的 FAILED 写章任务并重置为 PENDING，
 * 任务会保留最新返工稿从审查继续（行为与任务中心「重试」一致）。
 */
export async function retryFailedChapter(chapter: any): Promise<{ ok: boolean; message: string }> {
  const projectId = chapter?.project_id
  const chapterNumber = chapter?.chapter_number
  if (!projectId || chapterNumber == null) {
    return { ok: false, message: '缺少项目或章节编号，无法定位写章任务' }
  }
  const data: any = await get('/api/tasks', {
    project_id: projectId,
    task_type: 'write_chapter',
    status: 'FAILED',
    page_size: 100,
  })
  const items = data?.items || []
  const task = items.find(
    (t: any) =>
      Number(t?.payload?.chapter_number) === Number(chapterNumber) ||
      (t?.result?.chapter_id && t.result.chapter_id === chapter?._id),
  )
  if (!task) {
    return {
      ok: false,
      message: '未找到该章失败的写章任务，可到「任务中心」按失败状态查看，或重新生产该章',
    }
  }
  await post(`/api/tasks/${task._id || task.id}/retry`)
  return { ok: true, message: '已重试：任务将保留最新稿，从审查继续' }
}
