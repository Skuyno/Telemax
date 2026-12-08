import type { MessageKind } from '~/types/chat'

export function messagePreview(body: string, kind?: MessageKind) {
  return kind === 'voice' ? 'Голосовое сообщение' : body
}
