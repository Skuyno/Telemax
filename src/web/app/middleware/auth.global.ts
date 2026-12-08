export default defineNuxtRouteMiddleware((to) => {
  const auth = useAuthStore()
  const chatId = openChatId(to.query.openChat)
  const query = chatId ? { openChat: chatId } : {}

  if (to.path === '/login') {
    if (auth.isAuthenticated) {
      return navigateTo({ path: '/', query })
    }
    return
  }

  if (!auth.isAuthenticated) {
    return navigateTo({ path: '/login', query })
  }
})
