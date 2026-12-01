import { test, expect } from '@playwright/test'

async function mockLibraryApi(page) {
  // 只拦截后端根路径 /api，不能误伤 Vite 的 /src/api/client.js 模块。
  await page.route((url) => url.pathname.startsWith('/api/'), async (route) => {
    const path = new URL(route.request().url()).pathname
    const body = path === '/api/documents' ? { documents: [] } : { skills: [] }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
  })
}

test('空用户名和密码不会发请求，并显示真实校验错误', async ({ page }) => {
  await mockLibraryApi(page)
  await page.goto('/')
  await expect(page.locator('.auth-card')).toBeVisible()
  await page.locator('.auth-submit').click()
  await expect(page.locator('.auth-error')).toHaveText('用户名和密码不能为空')
})

test('注册后发送消息，浏览器逐事件渲染 SSE 并采用最终答案', async ({ page }) => {
  await mockLibraryApi(page)
  await page.route('**/api/auth/register', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        token: 'access-token', refresh_token: 'refresh-token', username: 'playwright_user',
      }),
    })
  })
  await page.route('**/api/chat/stream', async (route) => {
    expect(route.request().postDataJSON()).toMatchObject({ message: '验证流式', use_rag: false })
    const events = [
      ['start', { run_id: 'run-browser-1', message: '验证流式' }],
      ['route', { mode: 'chat' }],
      ['token', { content: '第一段 ' }],
      ['token', { content: '第二段' }],
      ['done', { answer: '流式回答完成', interrupted: false }],
    ]
    const body = events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('')
    await route.fulfill({ status: 200, contentType: 'text/event-stream', body })
  })

  await page.goto('/')
  await page.locator('.auth-tab').filter({ hasText: '注册' }).click()
  await page.getByLabel('用户名').fill('playwright_user')
  await page.getByLabel('密码').fill('12345678')
  await page.locator('.auth-submit').click()
  await expect(page.locator('.auth-card')).toHaveCount(0)

  await page.locator('.input-box').fill('验证流式')
  await page.locator('.input-box').press('Enter')
  await expect(page.locator('.bubble.user')).toHaveText('验证流式')
  await expect(page.locator('.answer-text')).toHaveText('流式回答完成')
  await expect(page.locator('.send-btn')).toHaveText('➤')

  const stored = await page.evaluate(() => ({
    access: localStorage.getItem('agi_auth_token'),
    refresh: localStorage.getItem('agi_auth_refresh'),
  }))
  expect(stored).toEqual({ access: 'access-token', refresh: 'refresh-token' })
})
