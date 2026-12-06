<script setup lang="ts">
import type { Attachment } from '~/types/chat'

defineProps<{ attachment: Attachment; duration: number; own: boolean }>()
const emit = defineEmits<{ error: [] }>()
</script>

<template>
  <ChatAudioPlayer
    :file-id="attachment.id"
    :src="attachment.url"
    :size="attachment.size"
    :own="own"
    :voice-duration="duration"
    @error="emit('error')"
  />
</template>
