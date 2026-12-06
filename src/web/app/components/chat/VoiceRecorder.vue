<script setup lang="ts">
import type { VoiceMessageInput } from '~/types/chat'

const props = defineProps<{
  chatId: string
  disabled?: boolean
  send: (chatId: string, voice: VoiceMessageInput) => Promise<void>
}>()
const active = defineModel<boolean>('active', { required: true })
const { uploadFile } = useFiles()
const MAX_SECONDS = 600

const phase = ref<'idle' | 'permission' | 'recording' | 'stopping' | 'ready' | 'sending'>('idle')
const supported = ref(false)
const seconds = ref(0)
const error = ref('')
const uploadProgress = ref<number | null>(null)
const elapsed = computed(() => `${Math.floor(seconds.value / 60)}:${String(seconds.value % 60).padStart(2, '0')}`)
let stream: MediaStream | undefined
let recorder: MediaRecorder | undefined
let timer: ReturnType<typeof setInterval> | undefined
let limit: ReturnType<typeof setTimeout> | undefined
let attempt = 0
let draft: { file: File; input: VoiceMessageInput } | undefined

onMounted(() => {
  supported.value = !!navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== 'undefined'
})

function release() {
  clearInterval(timer)
  clearTimeout(limit)
  stream?.getTracks().forEach((track) => track.stop())
  stream = undefined
}

function cancel() {
  attempt++
  if (recorder?.state === 'recording') recorder.stop()
  recorder = undefined
  release()
  draft = undefined
  error.value = ''
  phase.value = 'idle'
  active.value = false
}

function stop() {
  if (recorder?.state !== 'recording') return
  phase.value = 'stopping'
  recorder.stop()
  release()
}

async function start() {
  if (props.disabled || phase.value !== 'idle') return
  const current = ++attempt
  active.value = true
  phase.value = 'permission'
  seconds.value = 0
  try {
    const microphone = await navigator.mediaDevices.getUserMedia({ audio: true })
    if (current !== attempt) {
      microphone.getTracks().forEach((track) => track.stop())
      return
    }

    stream = microphone
    const capture = new MediaRecorder(microphone)
    recorder = capture
    const chunks: Blob[] = []
    let startedAt = performance.now()
    const updateTime = () => {
      seconds.value = Math.min(MAX_SECONDS, Math.floor((performance.now() - startedAt) / 1000))
    }
    capture.ondataavailable = ({ data }) => { if (data.size) chunks.push(data) }
    capture.onerror = () => {
      if (current !== attempt) return
      cancel()
      active.value = true
      error.value = 'Запись прервалась. Попробуйте ещё раз.'
    }
    capture.onstop = () => {
      if (current !== attempt) return
      updateTime()
      release()
      recorder = undefined
      if (!chunks.length) {
        phase.value = 'idle'
        error.value = 'Запись пустая. Попробуйте ещё раз.'
        return
      }

      const type = capture.mimeType || chunks[0]!.type
      const extension = type.includes('mp4') ? 'm4a' : type.includes('ogg') ? 'ogg' : 'webm'
      draft = {
        file: new File(chunks, `Голосовое сообщение.${extension}`, { type }),
        input: { fileId: '', durationSeconds: Math.max(1, seconds.value), clientMessageId: randomId() },
      }
      seconds.value = draft.input.durationSeconds
      phase.value = 'ready'
    }
    capture.start()
    startedAt = performance.now()
    error.value = ''
    phase.value = 'recording'
    timer = setInterval(updateTime, 250)
    limit = setTimeout(stop, MAX_SECONDS * 1000)
  } catch (e) {
    if (current !== attempt) return
    release()
    recorder = undefined
    phase.value = 'idle'
    error.value = (e as Error).name === 'NotAllowedError'
      ? 'Разрешите доступ к микрофону в браузере.'
      : 'Не удалось включить микрофон.'
  }
}

async function send() {
  if (!draft || phase.value !== 'ready' || props.disabled) return
  const voice = draft
  const current = attempt
  const chatId = props.chatId
  phase.value = 'sending'
  error.value = ''
  uploadProgress.value = voice.input.fileId ? null : 0
  try {
    if (!voice.input.fileId) {
      const file = await uploadFile(chatId, voice.file, (progress) => {
        if (current === attempt) uploadProgress.value = progress
      })
      voice.input.fileId = file.id
    }
    if (current !== attempt) return
    uploadProgress.value = null
    await props.send(chatId, voice.input)
    if (current === attempt) cancel()
  } catch (e) {
    if (current !== attempt) return
    error.value = extractApiErrorMessage(e, 'Не удалось отправить голосовое сообщение')
    phase.value = 'ready'
  }
}

onBeforeUnmount(cancel)
</script>

<template>
  <button
    v-if="!active && supported"
    type="button"
    class="voice__mic"
    aria-label="Записать голосовое сообщение"
    title="Записать голосовое сообщение"
    :disabled="disabled"
    @click="start"
  >
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
      <rect x="9" y="2" width="6" height="13" rx="3" />
      <path d="M5 10v2a7 7 0 0 0 14 0v-2m-7 9v3m-3 0h6" />
    </svg>
  </button>
  <div v-else-if="active" class="voice" @keydown.esc.stop="phase !== 'sending' && cancel()">
    <div class="voice__status" role="status">
      <span v-if="error" class="voice__error">{{ error }}</span>
      <span v-else-if="phase === 'permission'">Ожидаем доступ к микрофону…</span>
      <span v-else-if="phase === 'recording'">Запись {{ elapsed }}</span>
      <span v-else-if="phase === 'stopping'">Завершаем запись…</span>
      <span v-else-if="phase === 'sending'">
        {{ uploadProgress === null ? 'Отправляем…' : `Загрузка ${Math.round(uploadProgress * 100)}%` }}
      </span>
      <span v-else>Голосовое сообщение · {{ elapsed }}</span>
    </div>
    <button v-if="phase !== 'sending'" type="button" class="voice__action" @click="cancel">Отмена</button>
    <button v-if="phase === 'idle'" type="button" class="voice__action is-primary" @click="start">Повторить</button>
    <button v-if="phase === 'recording'" type="button" class="voice__action is-primary" @click="stop">Стоп</button>
    <button v-if="phase === 'ready'" type="button" class="voice__action is-primary" @click="send">Отправить</button>
  </div>
</template>

<style scoped>
.voice {
  display: flex;
  flex: 1;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-height: 48px;
}

.voice__status {
  flex: 1 1 120px;
  color: var(--color-text);
  font: 12px var(--font-mono);
}

.voice__error {
  color: var(--color-error);
}

.voice__action,
.voice__mic {
  min-height: 40px;
  padding: 6px 10px;
  border: 1px solid var(--chat-line);
  border-radius: var(--chat-radius);
  background: var(--color-ground);
  color: var(--color-text);
  font: 12px var(--font-mono);
  cursor: pointer;
}

.voice__action.is-primary,
.voice__mic {
  border-color: var(--color-accent);
  background: var(--color-accent);
  color: var(--color-ink);
}

.voice__mic {
  display: grid;
  flex: none;
  place-items: center;
  width: 48px;
  height: 48px;
  border-radius: var(--chat-radius-lg);
}

.voice__mic svg {
  width: 20px;
  height: 20px;
}

.voice__mic:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
</style>
