import type { UserResponse } from '~/types/auth'
import type {
  Chat,
  ChatMemberResponse,
  ChatResponse,
  GroupMember,
  Message,
  MessageResponse,
  PinnedMessageResponse,
  PinScope,
  UserSearchResult,
  VoiceMessageInput,
  WsEvent,
} from '~/types/chat'

const PAGE_SIZE = 50
const SEARCH_LIMIT = 20
const TYPING_THROTTLE_MS = 2500
const SAVED_TITLE = 'Избранное'

const lastTypingSentByChatId = new Map<string, number>()

/** Чаты, для которых уже идёт подгрузка старых сообщений, — чтобы скролл не слал дубли. */
const loadingOlder = new Set<string>()
/** Номер последнего поискового запроса: ответы на устаревшие запросы отбрасываем. */
let searchSeq = 0

function toMessage(raw: MessageResponse): Message {
  return {
    id: raw.id,
    chatId: raw.chat_id,
    senderId: raw.sender_id,
    body: raw.body,
    createdAt: raw.created_at,
    editedAt: raw.edited_at,
    isDeleted: raw.is_deleted,
    attachmentIds: raw.attachment_file_ids ?? [],
    kind: raw.kind ?? 'text',
    voiceDurationSeconds: raw.voice_duration_seconds ?? null,
    replyToId: raw.reply_to_message_id ?? null,
    forwardedFromSenderId: raw.forwarded_from_sender_id ?? null,
    isService: raw.kind === 'service',
    serviceAction: raw.service_action ?? null,
    serviceTargetId: raw.service_target_message_id ?? null,
  }
}

function authorIds(page: MessageResponse[]): string[] {
  return page.flatMap((raw) =>
    raw.forwarded_from_sender_id ? [raw.sender_id, raw.forwarded_from_sender_id] : [raw.sender_id],
  )
}

function isPageActive(): boolean {
  return document.visibilityState === 'visible' && document.hasFocus()
}

function displayName(user: UserResponse): string {
  return user.display_name ?? user.username
}

export function useChats() {
  const api = useApi()
  const chatStore = useChatStore()

  async function loadChats() {
    const me = chatStore.meId
    if (!me) {
      chatStore.isLoadingChats = false
      chatStore.chatsError = 'Не удалось загрузить профиль. Обновите страницу.'
      return
    }

    chatStore.isLoadingChats = true
    chatStore.chatsError = ''
    try {
      const chats = await api<ChatResponse[]>('/chats')

      // Бэкенд не отдаёт собеседника в списке: берём участников каждого чата отдельно.
      const members = await Promise.all(
        chats.map((chat) => api<ChatMemberResponse[]>(`/chats/${chat.id}/members`)),
      )
      // Чат с самим собой — единственный участник это я.
      const peerIds = members.map((list, index) =>
        chats[index]!.type === 'group'
          ? me
          : (list.find((member) => member.user_id !== me)?.user_id ?? me),
      )

      const uniqueIds = [...new Set(peerIds)]
      const users = uniqueIds.length
        ? await api<UserResponse[]>('/users', { query: { ids: uniqueIds } })
        : []
      const userById = new Map(users.map((user) => [user.id, user]))

      chatStore.setChats(
        chats.map((chat, index): Chat => {
          const isGroup = chat.type === 'group'
          const isNotifications = chat.type === 'notifications'
          const peer = userById.get(peerIds[index]!)
          // A notifications chat also has exactly one member (yourself),
          // same shape as a self-chat ("Избранное") — type must win over
          // that heuristic, checked first, or every notifications chat
          // would be mislabeled as your saved-messages chat.
          const isSaved = !isGroup && !isNotifications && peerIds[index] === me
          const title = isGroup
            ? (chat.title ?? 'Группа')
            : isNotifications
              ? (chat.title ?? 'Уведомления')
              : isSaved
                ? SAVED_TITLE
                : peer
                  ? displayName(peer)
                  : 'Неизвестный пользователь'
          const last = chat.last_message
          return {
            id: chat.id,
            type: chat.type,
            title,
            initials: toInitials(title),
            peerId: peerIds[index]!,
            avatarUrl: isGroup
              ? (chat.avatar_url ?? null)
              : isSaved || isNotifications
                ? null
                : (peer?.avatar_url ?? null),
            unreadCount: chat.unread_count,
            memberCount: isGroup ? members[index]!.length : undefined,
            isSaved,
            pinnedRank: chat.is_pinned ? index : undefined,
            lastMessage: last
              ? {
                  body: messagePreview(last.body, last.kind),
                  createdAt: last.created_at,
                  authorLabel: last.sender_id === me && !isSaved ? 'Вы' : undefined,
                }
              : undefined,
          }
        }),
      )
    } catch (e) {
      chatStore.chatsError = extractApiErrorMessage(e, 'Не удалось загрузить чаты')
    } finally {
      chatStore.isLoadingChats = false
    }
  }

  /** Последние сообщения чата. Бэкенд отдаёт новые→старые, в ленте нужно наоборот. */
  async function loadMessages(chatId: string) {
    const page = await api<MessageResponse[]>(`/chats/${chatId}/messages`, {
      query: { limit: PAGE_SIZE },
    })
    chatStore.setMessages(chatId, page.map(toMessage).reverse(), page.length === PAGE_SIZE)
    ensureProfiles(authorIds(page))
  }

  async function loadOlderMessages(chatId: string) {
    const oldest = chatStore.messagesByChatId[chatId]?.[0]
    if (!oldest || !chatStore.hasMoreByChatId[chatId] || loadingOlder.has(chatId)) return

    loadingOlder.add(chatId)
    try {
      const page = await api<MessageResponse[]>(`/chats/${chatId}/messages`, {
        query: { limit: PAGE_SIZE, before_msg_id: oldest.id },
      })
      chatStore.prependMessages(chatId, page.map(toMessage).reverse(), page.length === PAGE_SIZE)
      ensureProfiles(authorIds(page))
    } finally {
      loadingOlder.delete(chatId)
    }
  }

  async function sendMessage(
    chatId: string,
    body: string,
    attachmentIds: string[] = [],
    replyToId: string | null = null,
    voice?: VoiceMessageInput,
  ) {
    const text = body.trim()
    if (!voice && !text && !attachmentIds.length) return

    const saved = await api<MessageResponse>(`/chats/${chatId}/messages`, {
      method: 'POST',
      // client_msg_id — ключ идемпотентности: повтор запроса не создаст дубль.
      body: {
        body: voice ? '' : text,
        client_msg_id: voice?.clientMessageId ?? randomId(),
        attachment_file_ids: voice ? [voice.fileId] : attachmentIds,
        reply_to_message_id: replyToId,
        ...(voice ? { kind: 'voice', voice_duration_seconds: voice.durationSeconds } : {}),
      },
    })
    chatStore.addMessage(toMessage(saved))
  }

  async function forwardMessages(targetChatId: string, sources: Message[]) {
    if (!sources.length) return
    const saved = await api<MessageResponse[]>(`/chats/${targetChatId}/messages/forward`, {
      method: 'POST',
      body: {
        source_chat_id: sources[0]!.chatId,
        source_message_ids: sources.map((message) => message.id),
        client_msg_id: randomId(),
      },
    })
    for (const raw of saved) chatStore.addMessage(toMessage(raw))
    ensureProfiles(authorIds(saved))
  }

  async function loadPinned(chatId: string) {
    const pinned = await api<PinnedMessageResponse[]>(`/chats/${chatId}/messages/pinned`)
    chatStore.setPinnedMessages(
      chatId,
      pinned
        .filter((raw) => !raw.is_deleted)
        .map((raw) => ({ ...toMessage(raw), pinScope: raw.pin_scope })),
    )
    ensureProfiles(authorIds(pinned))
  }

  async function pinMessage(chatId: string, messageId: string, scope: PinScope) {
    await api(`/chats/${chatId}/messages/${messageId}/pin`, { method: 'POST', body: { scope } })
    await loadPinned(chatId)
  }

  async function unpinMessage(chatId: string, messageId: string, scope: PinScope) {
    await api(`/chats/${chatId}/messages/${messageId}/pin`, { method: 'DELETE', body: { scope } })
    await loadPinned(chatId)
  }

  async function editMessage(chatId: string, messageId: string, body: string) {
    const saved = await api<MessageResponse>(`/chats/${chatId}/messages/${messageId}`, {
      method: 'PATCH',
      body: { body: body.trim() },
    })
    chatStore.patchMessage(chatId, messageId, toMessage(saved))
  }

  async function deleteMessage(chatId: string, messageId: string) {
    await api(`/chats/${chatId}/messages/${messageId}`, { method: 'DELETE' })
    chatStore.patchMessage(chatId, messageId, { isDeleted: true, body: '', attachmentIds: [] })
  }

  async function deleteMessages(chatId: string, messageIds: string[]) {
    if (!messageIds.length) return
    await api(`/chats/${chatId}/messages/delete`, {
      method: 'POST',
      body: { message_ids: messageIds },
    })
    for (const messageId of messageIds) {
      chatStore.patchMessage(chatId, messageId, { isDeleted: true, body: '', attachmentIds: [] })
    }
  }

  async function searchMessages(chatId: string, query: string): Promise<Message[]> {
    const found = await api<MessageResponse[]>(`/chats/${chatId}/messages/search`, {
      query: { query, limit: SEARCH_LIMIT },
    })
    return found.map(toMessage)
  }

  async function loadUntil(chatId: string, messageId: string): Promise<boolean> {
    for (let page = 0; page < 20; page++) {
      if (chatStore.messagesByChatId[chatId]?.some((item) => item.id === messageId)) return true
      if (!chatStore.hasMoreByChatId[chatId]) return false
      await loadOlderMessages(chatId)
    }
    return false
  }

  /** Поиск людей по началу username; себя из выдачи убираем. */
  async function searchUsers(raw: string) {
    const tag = raw.trim().replace(/^@/, '')
    const seq = ++searchSeq

    if (!tag) {
      chatStore.userResults = []
      chatStore.isSearchingUsers = false
      return
    }

    chatStore.isSearchingUsers = true
    try {
      const users = await api<UserResponse[]>('/users/search', {
        method: 'POST',
        body: { tag, limit: SEARCH_LIMIT },
      })
      if (seq !== searchSeq) return

      chatStore.userResults = users
        .filter((user) => user.id !== chatStore.meId)
        .map((user) => {
          const title = displayName(user)
          return {
            id: user.id,
            username: user.username,
            title,
            initials: toInitials(title),
            avatarUrl: user.avatar_url,
          }
        })
    } catch {
      if (seq === searchSeq) chatStore.userResults = []
    } finally {
      if (seq === searchSeq) chatStore.isSearchingUsers = false
    }
  }

  /** Открывает личный чат с человеком: бэкенд вернёт существующий или создаст новый. */
  async function openChatWith(user: UserSearchResult) {
    const chat = await api<{ id: string }>('/chats/direct', {
      method: 'POST',
      body: { peer_user_id: user.id },
    })

    if (!chatStore.chats.some((item) => item.id === chat.id)) {
      chatStore.setChats([
        ...chatStore.chats,
        {
          id: chat.id,
          type: 'direct',
          title: user.title,
          initials: user.initials,
          peerId: user.id,
          avatarUrl: user.avatarUrl,
          unreadCount: 0,
        },
      ])
    }

    chatStore.setSearch('')
    chatStore.userResults = []
    chatStore.setActiveChat(chat.id)
  }

  async function createGroupChat(title: string, members: UserSearchResult[]) {
    const chat = await api<{ id: string }>('/chats/group', {
      method: 'POST',
      body: { title: title.trim(), member_ids: members.map((user) => user.id) },
    })

    if (!chatStore.chats.some((item) => item.id === chat.id)) {
      chatStore.setChats([
        ...chatStore.chats,
        {
          id: chat.id,
          type: 'group',
          title: title.trim(),
          initials: toInitials(title.trim()),
          peerId: chatStore.meId ?? '',
          avatarUrl: null,
          unreadCount: 0,
          memberCount: members.length + 1,
        },
      ])
    }

    chatStore.setSearch('')
    chatStore.userResults = []
    chatStore.setActiveChat(chat.id)
    return chat.id
  }

  async function ensureProfiles(userIds: string[]) {
    const unknown = [...new Set(userIds)].filter(
      (id) => id && id !== chatStore.meId && !chatStore.profileByUserId[id],
    )
    if (!unknown.length) return

    const users = await api<UserResponse[]>('/users', { query: { ids: unknown } }).catch(() => [])
    chatStore.setProfiles(
      users.map((user) => {
        const title = displayName(user)
        return { id: user.id, title, initials: toInitials(title), avatarUrl: user.avatar_url }
      }),
    )
  }

  async function loadMembers(chatId: string): Promise<GroupMember[]> {
    const members = await api<ChatMemberResponse[]>(`/chats/${chatId}/members`)
    const users = members.length
      ? await api<UserResponse[]>('/users', { query: { ids: members.map((item) => item.user_id) } })
      : []
    const userById = new Map(users.map((user) => [user.id, user]))

    chatStore.patchChat(chatId, { memberCount: members.length })

    return members.map((member): GroupMember => {
      const user = userById.get(member.user_id)
      const title = user ? displayName(user) : 'Неизвестный пользователь'
      return {
        id: member.user_id,
        username: user?.username ?? '',
        title,
        initials: toInitials(title),
        avatarUrl: user?.avatar_url ?? null,
        isOwner: member.role === 'owner',
      }
    })
  }

  async function addMembers(chatId: string, userIds: string[]) {
    await api(`/chats/${chatId}/members`, {
      method: 'POST',
      body: { user_ids: userIds },
    })
  }

  async function removeMember(chatId: string, memberId: string) {
    await api(`/chats/${chatId}/members/${memberId}`, { method: 'DELETE' })
  }

  async function renameGroup(chatId: string, title: string) {
    const next = title.trim()
    await api(`/chats/${chatId}`, { method: 'PATCH', body: { title: next } })
    chatStore.patchChat(chatId, { title: next, initials: toInitials(next) })
  }

  async function uploadGroupAvatar(chatId: string, file: File) {
    await api(`/chats/${chatId}/avatar`, {
      method: 'PUT',
      body: file,
      headers: { 'Content-Type': file.type },
    })
    await loadChats()
  }

  async function removeGroupAvatar(chatId: string) {
    await api(`/chats/${chatId}/avatar`, { method: 'DELETE' })
    await loadChats()
  }

  async function pinChat(chatId: string, pinned: boolean) {
    chatStore.setPinned(chatId, pinned)
    try {
      await api(`/chats/${chatId}/settings`, { method: 'PATCH', body: { is_pinned: pinned } })
    } catch (e) {
      chatStore.setPinned(chatId, !pinned)
      throw e
    }
  }

  async function openSavedChat() {
    const me = chatStore.meId
    if (!me) return

    const existing = chatStore.chats.find((item) => item.isSaved)
    if (existing) {
      chatStore.setActiveChat(existing.id)
      return
    }

    const chat = await api<{ id: string }>('/chats/direct', {
      method: 'POST',
      body: { peer_user_id: me },
    })

    if (!chatStore.chats.some((item) => item.id === chat.id)) {
      chatStore.setChats([
        ...chatStore.chats,
        {
          id: chat.id,
          type: 'direct',
          title: SAVED_TITLE,
          initials: toInitials(SAVED_TITLE),
          peerId: me,
          avatarUrl: null,
          unreadCount: 0,
          isSaved: true,
        },
      ])
    }

    chatStore.setActiveChat(chat.id)
  }

  /**
   * Новое сообщение из ws-gateway. Приходит всем участникам чата, в том числе
   * отправителю: своё сообщение уже добавлено после REST-ответа, addMessage
   * отсеет дубль по id.
   */
  function handleRealtimeEvent(raw: unknown) {
    const event = raw as WsEvent | null
    if (!event?.type) return

    switch (event.type) {
      case 'message.created': {
        const { data } = event
        const isKnownChat = chatStore.chats.some((chat) => chat.id === data.chat_id)
        chatStore.addMessage({
          id: data.message_id,
          chatId: data.chat_id,
          senderId: data.sender_id,
          body: data.body,
          createdAt: data.created_at,
          editedAt: null,
          isDeleted: false,
          attachmentIds: data.attachment_file_ids ?? [],
          kind: data.kind ?? 'text',
          voiceDurationSeconds: data.voice_duration_seconds ?? null,
          replyToId: data.reply_to_message_id ?? null,
          forwardedFromSenderId: data.forwarded_from_sender_id ?? null,
          isService: data.kind === 'service',
          serviceAction: data.service_action ?? null,
          serviceTargetId: data.service_target_message_id ?? null,
        })
        if (
          data.attachment_file_ids === undefined &&
          data.chat_id === chatStore.activeChatId &&
          data.sender_id !== chatStore.meId
        ) {
          syncRecentMessages(data.chat_id)
        }
        ensureProfiles(
          data.forwarded_from_sender_id
            ? [data.sender_id, data.forwarded_from_sender_id]
            : [data.sender_id],
        )

        // Написал человек, с которым чата ещё нет в списке, — подтягиваем список заново.
        if (!isKnownChat) loadChats()
        else if (data.sender_id !== chatStore.meId) chatStore.stopTyping(data.chat_id)

        if (
          data.chat_id === chatStore.activeChatId &&
          data.sender_id !== chatStore.meId &&
          isPageActive()
        ) {
          markRead(data.chat_id, data.message_id)
        }
        break
      }
      case 'message.updated':
        chatStore.patchMessage(event.data.chat_id, event.data.message_id, {
          body: event.data.body,
          editedAt: event.data.edited_at,
        })
        break
      case 'message.deleted':
        chatStore.patchMessage(event.data.chat_id, event.data.message_id, {
          isDeleted: true,
          body: '',
          attachmentIds: [],
        })
        break
      case 'presence':
        chatStore.setOnline(event.data.user_id, event.data.status === 'online')
        break
      case 'typing':
        if (event.data.user_id !== chatStore.meId) {
          chatStore.markTyping(event.data.chat_id, event.data.user_id)
          ensureProfiles([event.data.user_id])
        }
        break
      case 'message.read':
        if (event.data.user_id !== chatStore.meId) {
          chatStore.setPeerRead(event.data.chat_id, event.data.last_read_message_id)
        }
        break
      // Группа изменилась: сигнал говорит только «перечитай», данных в нём нет.
      case 'chat.sync_required':
        if (event.data.reason === 'message_pinned' || event.data.reason === 'message_unpinned') {
          loadPinned(event.data.chat_id).catch(() => {})
        } else {
          syncChat(event.data.chat_id)
        }
        break
    }
  }

  /** Перечитывает список чатов и закрывает чат, из которого нас убрали. */
  async function syncChat(chatId: string) {
    await loadChats()
    if (!chatStore.chats.some((chat) => chat.id === chatId)) chatStore.removeChat(chatId)
  }

  async function syncRecentMessages(chatId: string) {
    const recent = await api<MessageResponse[]>(`/chats/${chatId}/messages`, {
      query: { limit: 20 },
    }).catch(() => [])
    for (const raw of recent) {
      if (raw.attachment_file_ids?.length) {
        chatStore.patchMessage(chatId, raw.id, { attachmentIds: raw.attachment_file_ids })
      }
      if (raw.reply_to_message_id) {
        chatStore.patchMessage(chatId, raw.id, { replyToId: raw.reply_to_message_id })
      }
      if (raw.forwarded_from_sender_id) {
        chatStore.patchMessage(chatId, raw.id, { forwardedFromSenderId: raw.forwarded_from_sender_id })
      }
    }
    ensureProfiles(authorIds(recent))
  }

  async function markRead(chatId: string, lastMessageId?: string) {
    const messageId = lastMessageId ?? chatStore.messagesByChatId[chatId]?.at(-1)?.id
    if (!messageId) return

    chatStore.clearUnread(chatId)
    await api(`/chats/${chatId}/read`, {
      method: 'POST',
      body: { last_read_message_id: messageId },
    }).catch(() => {})
  }

  function sendTyping(chatId: string) {
    const now = Date.now()
    if (now - (lastTypingSentByChatId.get(chatId) ?? 0) < TYPING_THROTTLE_MS) return

    lastTypingSentByChatId.set(chatId, now)
    api(`/chats/${chatId}/typing`, { method: 'POST' }).catch(() => {})
  }

  /** Пока сокет был оборван, сообщения могли прийти мимо нас — перечитываем с сервера. */
  async function resync() {
    await loadChats()
    const chatId = chatStore.activeChatId
    if (chatId) {
      await loadMessages(chatId).catch(() => {})
      loadPinned(chatId).catch(() => {})
    }
  }

  return {
    loadChats,
    loadMessages,
    loadOlderMessages,
    sendMessage,
    forwardMessages,
    deleteMessages,
    loadPinned,
    pinMessage,
    unpinMessage,
    searchUsers,
    openChatWith,
    openSavedChat,
    pinChat,
    uploadGroupAvatar,
    removeGroupAvatar,
    createGroupChat,
    loadMembers,
    ensureProfiles,
    addMembers,
    removeMember,
    renameGroup,
    handleRealtimeEvent,
    resync,
    markRead,
    sendTyping,
    editMessage,
    deleteMessage,
    searchMessages,
    loadUntil,
  }
}
