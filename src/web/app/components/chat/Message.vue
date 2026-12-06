<script setup lang="ts">
import type { Message } from '~/types/chat'
import { formatMessageTime } from '~/utils/chatTime'

const props = defineProps<{
  message: Message
  own: boolean
  initials: string
  avatarUrl?: string | null
  read?: boolean
  authorName?: string
  hideStatus?: boolean
  highlighted?: boolean
  quote?: { authorName: string; body: string } | null
  forwardedFrom?: string
  canReply?: boolean
  selecting?: boolean
  selected?: boolean
}>()

const emit = defineEmits<{
  edit: []
  remove: []
  reply: []
  jumpReply: []
  menu: [x: number, y: number]
  toggleSelect: []
  openAvatar: []
}>()

const { onClickCapture, listeners } = useLongPress((x, y) => {
  if (props.message.isDeleted || props.selecting) return
  emit('menu', x, y)
})

function onLineClickCapture(event: MouseEvent) {
  if (!props.selecting) return
  event.preventDefault()
  event.stopPropagation()
  if (!props.message.isService) emit('toggleSelect')
}

const hasMedia = computed(
  () => !props.message.isDeleted && props.message.attachmentIds.length > 0,
)

const isMediaOnly = computed(() => hasMedia.value && !props.message.body)

const hasCaption = computed(() => hasMedia.value && Boolean(props.message.body))
</script>

<template>
  <div
    class="line"
    :class="[
      own ? 'line--out' : 'line--in',
      { 'is-highlighted': highlighted, 'is-selecting': selecting, 'is-selected': selected },
    ]"
    :data-message-id="message.id"
    @click.capture="onLineClickCapture"
  >
    <span v-if="selecting" class="line__check" aria-hidden="true">
      <svg v-if="selected" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3">
        <path d="M5 12.5l4.5 4.5L19 7.5" />
      </svg>
    </span>
    <button
      v-if="avatarUrl"
      type="button"
      class="line__avatar is-clickable"
      aria-label="Открыть фото"
      @click="emit('openAvatar')"
    >
      <UserAvatar :url="avatarUrl" :initials="initials" />
    </button>
    <span v-else class="line__avatar">
      <UserAvatar :url="avatarUrl" :initials="initials" />
    </span>

    <div
      class="bubble"
      v-on="listeners"
      @click.capture="onClickCapture"
      :class="{
        'is-own': own,
        'is-deleted': message.isDeleted,
        'has-media': hasMedia,
        'is-media': isMediaOnly,
        'has-caption': hasCaption,
      }"
    >
      <p v-if="authorName && !own" class="bubble__author">{{ authorName }}</p>

      <p v-if="message.isDeleted" class="bubble__body is-deleted">Сообщение удалено</p>

      <template v-else>
        <p v-if="forwardedFrom" class="bubble__forwarded">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path d="M14 9V5l7 7-7 7v-4.1c-5 0-8.5 1.6-11 5.1 1-5 4-10 11-11z" />
          </svg>
          Переслано от <b>{{ forwardedFrom }}</b>
        </p>
        <button
          v-if="quote"
          type="button"
          class="bubble__quote"
          aria-label="Перейти к сообщению, на которое ответили"
          @click="emit('jumpReply')"
        >
          <span class="bubble__quote-author">{{ quote.authorName }}</span>
          <span class="bubble__quote-body">{{ quote.body }}</span>
        </button>
        <div v-if="message.attachmentIds.length" class="bubble__attachments">
          <ChatAttachment
            v-for="fileId in message.attachmentIds"
            :key="fileId"
            :file-id="fileId"
            :voice-duration="message.kind === 'voice' ? (message.voiceDurationSeconds ?? 0) : undefined"
            :own="own"
          />
        </div>
        <p v-if="message.body" class="bubble__body">{{ message.body }}<span
            v-if="!hasMedia"
            class="bubble__spacer"
            aria-hidden="true"
          ><span v-if="message.editedAt" class="bubble__edited">изменено</span><span
            class="bubble__time"
          >{{ formatMessageTime(message.createdAt) }}</span><span
            v-if="own && !hideStatus"
            class="bubble__spacer-check"
          /></span></p>
      </template>

      <span class="bubble__meta">
        <span v-if="message.editedAt && !message.isDeleted" class="bubble__edited">изменено</span>
        <span class="bubble__time">{{ formatMessageTime(message.createdAt) }}</span>
        <svg
          v-if="own && !hideStatus && read"
          class="bubble__check"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          aria-label="прочитано"
        >
          <path d="M2 13l4 4 8-9" />
          <path d="M9 17l4-4.5" />
          <path d="M13 17l8-9" />
        </svg>
        <svg
          v-else-if="own && !hideStatus"
          class="bubble__check"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          aria-label="отправлено"
        >
          <path d="M4 13l5 5 11-12" />
        </svg>
      </span>
    </div>

    <div v-if="(own || canReply) && !message.isDeleted && !selecting" class="line__actions">
      <button
        v-if="canReply"
        type="button"
        class="line__action"
        aria-label="Ответить"
        title="Ответить"
        @click="emit('reply')"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M10 9V5l-7 7 7 7v-4.1c5 0 8.5 1.6 11 5.1-1-5-4-10-11-11z" />
        </svg>
      </button>
      <button
        v-if="own && message.body && message.kind !== 'voice'"
        type="button"
        class="line__action"
        aria-label="Изменить сообщение"
        @click="emit('edit')"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M4 20h4L19 9l-4-4L4 16v4z" />
          <path d="M14 5l4 4" />
        </svg>
      </button>
      <button
        v-if="own"
        type="button"
        class="line__action is-danger"
        aria-label="Удалить сообщение"
        @click="emit('remove')"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M4 7h16" />
          <path d="M9 7V4h6v3" />
          <path d="M6 7l1 13h10l1-13" />
        </svg>
      </button>
    </div>
  </div>
</template>

<style scoped>
.line {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  border-radius: var(--chat-radius-lg);
  transition: background 0.6s ease;
}

.line--in {
  justify-content: flex-start;
}

.line--out {
  flex-direction: row-reverse;
  justify-content: flex-start;
}

.line.is-highlighted {
  background: rgba(79, 216, 255, 0.12);
}

.line.is-selecting {
  position: relative;
  padding-left: 40px;
  cursor: pointer;
}

.line.is-selected {
  background: rgba(255, 204, 46, 0.08);
}

.line__check {
  position: absolute;
  top: 50%;
  left: 6px;
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  border: 2px solid var(--color-line);
  border-radius: 50%;
  color: var(--color-ink);
  transform: translateY(-50%);
}

.line.is-selected .line__check {
  background: var(--color-accent);
  border-color: var(--color-accent);
}

.line__check svg {
  width: 14px;
  height: 14px;
}

.line__avatar {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  flex: none;
  background: var(--color-surface);
  border: 1px solid var(--chat-line);
  border-radius: var(--chat-radius);
  font-family: var(--font-heading);
  font-weight: 600;
  font-size: 11px;
  color: var(--color-accent);
}

.line__avatar.is-clickable {
  padding: 0;
  cursor: zoom-in;
}

.bubble {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 8px 10px;
  max-width: 62%;
  padding: 10px 14px;
  background: var(--color-lift);
  border: 1px solid var(--chat-line);
  border-radius: var(--chat-radius-lg);
}

.bubble.has-media {
  position: relative;
  flex-direction: column;
  align-items: stretch;
  gap: 0;
  width: fit-content;
  padding: 0;
  overflow: hidden;
}

.bubble.has-media .bubble__meta {
  margin-left: auto;
}

.bubble.has-media .bubble__author {
  margin: 0;
  padding: 8px 12px 6px;
}

.bubble.has-caption .bubble__body {
  padding: 6px 68px 6px 12px;
}

.bubble.has-caption .bubble__meta {
  position: absolute;
  right: 12px;
  bottom: 6px;
  padding: 0;
}

.bubble.has-media :deep(.file) {
  max-width: none;
  border: none;
  border-radius: 0;
}

.bubble.is-media .bubble__meta {
  padding: 4px 9px;
  background: rgba(7, 11, 28, 0.78);
  border-radius: 999px;
}

.bubble.is-media:not(.is-deleted) .bubble__meta,
.bubble.is-own.is-media:not(.is-deleted) .bubble__meta {
  color: var(--color-text);
  opacity: 1;
}

.bubble.is-own.is-media:not(.is-deleted) .bubble__time,
.bubble.is-own.is-media:not(.is-deleted) .bubble__edited {
  color: var(--color-text);
}

.bubble.is-media .bubble__meta {
  position: absolute;
  right: 10px;
  bottom: 10px;
}

.bubble.is-media:not(:has(.media)) :deep(.file) {
  padding-right: 86px;
}

.bubble.is-media :deep(.audio) {
  padding-bottom: 14px;
}

.bubble.is-media :deep(.audio__info) {
  padding-right: 64px;
}

.bubble.is-own {
  background: var(--color-accent);
  border-color: var(--color-accent);
}

.bubble.is-deleted {
  background: transparent;
  border-style: dashed;
  border-color: var(--chat-line);
}

.bubble__forwarded {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  margin: 0;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--color-text-muted);
}

.bubble__forwarded b {
  overflow: hidden;
  font-family: var(--font-heading);
  font-weight: 600;
  color: var(--color-accent);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bubble.is-own .bubble__forwarded,
.bubble.is-own .bubble__forwarded b {
  color: var(--color-ink);
}

.bubble__forwarded svg {
  width: 13px;
  height: 13px;
  flex: none;
}

.bubble.has-media .bubble__forwarded {
  padding: 8px 12px 6px;
}

.bubble__quote {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  min-width: 0;
  padding: 5px 10px;
  background: rgba(230, 236, 255, 0.07);
  border: none;
  border-left: 3px solid var(--color-accent);
  border-radius: 6px;
  text-align: left;
  cursor: pointer;
}

.bubble.is-own .bubble__quote {
  background: rgba(11, 18, 54, 0.1);
  border-left-color: var(--color-ink);
}

.bubble.has-media .bubble__quote {
  width: auto;
  margin: 8px 8px 0;
}

.bubble__quote-author {
  font-family: var(--font-heading);
  font-weight: 600;
  font-size: 12px;
  color: var(--color-accent);
}

.bubble.is-own .bubble__quote-author {
  color: var(--color-ink);
}

.bubble__quote-body {
  overflow: hidden;
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--color-text-muted);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bubble.is-own .bubble__quote-body {
  color: var(--color-ink);
  opacity: 0.75;
}

.bubble__attachments {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
}

.bubble__author {
  width: 100%;
  margin: -2px 0 -5px;
  font-family: var(--font-heading);
  font-weight: 600;
  font-size: 12px;
  line-height: 1.2;
  color: var(--color-accent);
}

.bubble__body {
  margin: 0;
  font-family: var(--font-mono);
  font-size: 13px;
  line-height: 1.5;
  color: var(--color-text);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.bubble.is-own .bubble__body {
  color: var(--color-ink);
}

.bubble:not(.has-media):not(.is-deleted) {
  position: relative;
}

.bubble:not(.has-media):not(.is-deleted) .bubble__meta {
  position: absolute;
  right: 14px;
  bottom: 9px;
}

.bubble__spacer {
  display: inline-flex;
  gap: 4px;
  margin-left: 10px;
  visibility: hidden;
  pointer-events: none;
}

.bubble__spacer-check {
  width: 14px;
}

.bubble__body.is-deleted,
.bubble.is-own .bubble__body.is-deleted {
  font-style: italic;
  color: var(--color-text-dim);
}

.bubble__meta {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: none;
  margin-left: auto;
}

.bubble__time,
.bubble__edited {
  font-family: var(--font-mono);
  font-size: 10px;
  line-height: 1.8;
  color: var(--color-text-dim);
}

.bubble.is-own:not(.is-deleted) .bubble__meta {
  color: var(--color-ink);
  opacity: 0.7;
}

.bubble.is-own:not(.is-deleted) .bubble__time,
.bubble.is-own:not(.is-deleted) .bubble__edited {
  color: inherit;
}

.bubble__check {
  width: 14px;
  height: 14px;
}

.line__actions {
  display: flex;
  gap: 4px;
  align-self: flex-end;
  margin-bottom: 2px;
  opacity: 0;
  transition: opacity 0.15s ease;
}

.line:hover .line__actions,
.line__actions:focus-within {
  opacity: 1;
}

.line__action {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  background: var(--color-lift);
  border: 1px solid var(--chat-line);
  border-radius: var(--chat-radius);
  color: var(--color-text-muted);
  cursor: pointer;
}

.line__action:hover {
  color: var(--color-accent);
}

.line__action.is-danger:hover {
  color: var(--color-error);
}

.line__action svg {
  width: 15px;
  height: 15px;
}

@media (max-width: 900px) {
  .bubble {
    max-width: 78%;
  }

}

@media (hover: none) {
  .line__actions {
    display: none;
  }

  .bubble {
    -webkit-touch-callout: none;
    user-select: none;
  }
}
</style>
