import { defineStore } from 'pinia'
import type { Chat, ChatProfile, Message, PinnedMessage, UserSearchResult } from '~/types/chat'

const TYPING_TTL_MS = 4000
const ACTIVE_CHAT_KEY = 'telemax.active-chat'

function lastActivity(chat: Chat): string {
  return chat.lastMessage?.createdAt ?? ''
}

function compareChats(a: Chat, b: Chat): number {
  const aPinned = a.pinnedRank !== undefined
  const bPinned = b.pinnedRank !== undefined
  if (aPinned !== bPinned) return aPinned ? -1 : 1
  if (aPinned && bPinned) return a.pinnedRank! - b.pinnedRank!
  return lastActivity(b).localeCompare(lastActivity(a))
}

export const useChatStore = defineStore('chat', {
  state: () => ({
    chats: [] as Chat[],
    messagesByChatId: {} as Record<string, Message[]>,
    /** Есть ли у чата сообщения старше уже загруженных. */
    hasMoreByChatId: {} as Record<string, boolean>,
    activeChatId: null as string | null,
    search: '',
    isLoadingChats: true,
    chatsError: '',
    /** Люди из POST /users/search по текущей строке поиска. */
    userResults: [] as UserSearchResult[],
    isSearchingUsers: false,
    /** Растёт при «Новый чат» — сайдбар по нему ставит фокус в поиск. */
    searchFocusTick: 0,
    onlineByUserId: {} as Record<string, boolean>,
    profileByUserId: {} as Record<string, ChatProfile>,
    typingUntilByChatId: {} as Record<string, number>,
    typingUserIdByChatId: {} as Record<string, string>,
    peerReadMessageIdByChatId: {} as Record<string, string>,
    pinnedByChatId: {} as Record<string, PinnedMessage[]>,
    now: Date.now(),
  }),

  getters: {
    visibleChats: (state): Chat[] => {
      const query = state.search.trim().replace(/^@/, '').toLowerCase()
      if (!query) return state.chats
      return state.chats.filter((chat) => chat.title.toLowerCase().includes(query))
    },

    activeChat: (state): Chat | null =>
      state.chats.find((chat) => chat.id === state.activeChatId) ?? null,

    activeMessages: (state): Message[] =>
      state.activeChatId ? (state.messagesByChatId[state.activeChatId] ?? []) : [],

    /** Кто «я» — по нему сообщение считается исходящим. */
    meId(): string | null {
      return useAuthStore().user?.id ?? null
    },

    isPeerOnline: (state) => (chat: Chat) =>
      !chat.isSaved && Boolean(state.onlineByUserId[chat.peerId]),

    isPeerTyping: (state) => (chatId: string) =>
      !state.chats.find((chat) => chat.id === chatId)?.isSaved &&
      (state.typingUntilByChatId[chatId] ?? 0) > state.now,

    isMessageRead: (state) => (message: Message) => {
      const readId = state.peerReadMessageIdByChatId[message.chatId]
      return Boolean(readId && message.id <= readId)
    },
  },

  actions: {
    /** Бэкенд отдаёт чаты без сортировки — сверху те, где писали последними. */
    setChats(chats: Chat[]) {
      this.chats = [...chats].sort(compareChats)
    },

    setPinned(chatId: string, pinned: boolean) {
      const chat = this.chats.find((item) => item.id === chatId)
      if (!chat) return
      const ranks = this.chats.flatMap((item) => (item.pinnedRank === undefined ? [] : [item.pinnedRank]))
      chat.pinnedRank = pinned ? Math.min(0, ...ranks) - 1 : undefined
      this.setChats(this.chats)
    },

    setMessages(chatId: string, messages: Message[], hasMore: boolean) {
      this.messagesByChatId[chatId] = messages
      this.hasMoreByChatId[chatId] = hasMore
    },

    prependMessages(chatId: string, older: Message[], hasMore: boolean) {
      this.messagesByChatId[chatId] = [...older, ...(this.messagesByChatId[chatId] ?? [])]
      this.hasMoreByChatId[chatId] = hasMore
    },

    setSearch(search: string) {
      this.search = search
    },

    setActiveChat(chatId: string | null) {
      this.activeChatId = chatId
      if (import.meta.client) {
        if (chatId) localStorage.setItem(ACTIVE_CHAT_KEY, chatId)
        else localStorage.removeItem(ACTIVE_CHAT_KEY)
      }
    },

    hasSavedChat(): boolean {
      return import.meta.client && Boolean(localStorage.getItem(ACTIVE_CHAT_KEY))
    },

    restoreActiveChat() {
      if (!import.meta.client || this.activeChatId) return
      const saved = localStorage.getItem(ACTIVE_CHAT_KEY)
      if (saved && this.chats.some((chat) => chat.id === saved)) this.activeChatId = saved
    },

    requestSearchFocus() {
      this.searchFocusTick++
    },

    setOnline(userId: string, online: boolean) {
      this.onlineByUserId[userId] = online
    },

    markTyping(chatId: string, userId?: string) {
      this.typingUntilByChatId[chatId] = Date.now() + TYPING_TTL_MS
      if (userId) this.typingUserIdByChatId[chatId] = userId
      this.now = Date.now()
    },

    stopTyping(chatId: string) {
      delete this.typingUntilByChatId[chatId]
      delete this.typingUserIdByChatId[chatId]
    },

    setProfiles(profiles: ChatProfile[]) {
      for (const profile of profiles) this.profileByUserId[profile.id] = profile
    },

    setPeerRead(chatId: string, messageId: string) {
      const current = this.peerReadMessageIdByChatId[chatId]
      if (!current || messageId > current) this.peerReadMessageIdByChatId[chatId] = messageId
    },

    patchChat(chatId: string, patch: Partial<Chat>) {
      const chat = this.chats.find((item) => item.id === chatId)
      if (chat) Object.assign(chat, patch)
    },

    removeChat(chatId: string) {
      this.chats = this.chats.filter((item) => item.id !== chatId)
      delete this.messagesByChatId[chatId]
      delete this.hasMoreByChatId[chatId]
      if (this.activeChatId === chatId) this.setActiveChat(null)
    },

    clearUnread(chatId: string) {
      const chat = this.chats.find((item) => item.id === chatId)
      if (chat) chat.unreadCount = 0
    },

    tick() {
      this.now = Date.now()
    },

    /** Добавляет сообщение в ленту и поднимает чат наверх списка. */
    addMessage(message: Message) {
      const list = this.messagesByChatId[message.chatId] ?? []
      const existing = list.find((item) => item.id === message.id)
      if (existing) {
        if (message.attachmentIds.length && !existing.attachmentIds.length) {
          this.patchMessage(message.chatId, message.id, { attachmentIds: message.attachmentIds })
        }
        if (message.replyToId && !existing.replyToId) {
          this.patchMessage(message.chatId, message.id, { replyToId: message.replyToId })
        }
        if (message.forwardedFromSenderId && !existing.forwardedFromSenderId) {
          this.patchMessage(message.chatId, message.id, {
            forwardedFromSenderId: message.forwardedFromSenderId,
          })
        }
        return
      }
      list.push(message)
      this.messagesByChatId[message.chatId] = [...list]

      const chat = this.chats.find((item) => item.id === message.chatId)
      if (chat) {
        chat.lastMessage = {
          body: messagePreview(message.body, message.kind),
          createdAt: message.createdAt,
          authorLabel: message.senderId === this.meId && !chat.isSaved ? 'Вы' : undefined,
        }
        if (message.senderId !== this.meId && message.chatId !== this.activeChatId) {
          chat.unreadCount += 1
        }
        this.setChats(this.chats)
      }
    },

    setPinnedMessages(chatId: string, pinned: PinnedMessage[]) {
      this.pinnedByChatId[chatId] = pinned
    },

    patchMessage(chatId: string, messageId: string, patch: Partial<Message>) {
      const pinned = this.pinnedByChatId[chatId]
      if (pinned?.some((item) => item.id === messageId)) {
        this.pinnedByChatId[chatId] = pinned
          .map((item) => (item.id === messageId ? { ...item, ...patch } : item))
          .filter((item) => !item.isDeleted)
      }

      const list = this.messagesByChatId[chatId]
      if (!list) return
      const index = list.findIndex((item) => item.id === messageId)
      if (index === -1) return

      const next = [...list]
      next[index] = { ...next[index]!, ...patch }
      this.messagesByChatId[chatId] = next

      const chat = this.chats.find((item) => item.id === chatId)
      if (chat && index === list.length - 1) {
        const visible = [...next].reverse().find((item) => !item.isDeleted)
        chat.lastMessage = visible
          ? {
              body: messagePreview(visible.body, visible.kind),
              createdAt: visible.createdAt,
              authorLabel: visible.senderId === this.meId && !chat.isSaved ? 'Вы' : undefined,
            }
          : undefined
      }
    },

    reset() {
      this.$reset()
    },
  },
})
