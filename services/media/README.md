# Analyze Media

The production conversation controller runs `bin/analyze_media`. FFmpeg decodes the selected
audio track locally as the conversation user. The loopback API accepts one question and up
to 300 seconds of mono 24 kHz audio. It accepts no paths, URLs or model selection.
A disposable container gives the WAV to Astra 6.3 as a native Codex `localAudio` input.
Video files contribute only their audio track. No frame sampling, transcription service,
API-key fallback, bulk ingestion or scheduled processing is involved.

## Install or renew

From the project root on the Docker host, build the helper and sign in to the dedicated
volume. Complete the device sign-in privately with the subscription intended for this bot.

```sh
docker build -t wendy-media:active services/media
docker run --rm -it --entrypoint codex --mount type=volume,source=wendy-media-codex,target=/login wendy-media:active login --device-auth
docker run --rm --entrypoint codex --mount type=volume,source=wendy-media-codex,target=/login wendy-media:active login status
```

Use the same login command to renew. To disconnect, run the same container with
`logout` in place of `login status`. The model and pinned Codex version are independent
of the default chat model, workers and the existing shared ChatGPT plan connection.
The helper's only persistent mount is its private Codex home. Treat it as a credential.
Never mount it in a worker or copy it into a workspace. Audio lives in a temporary
filesystem. Docker logging is disabled for each request. The question and final answer
are normal conversation tool events and may appear in the protected brain viewer.

## Verification

From a controller turn, run `analyze_media file.ogg 'How many beeps are there?'`.
For a video use `analyze_media --start 15 --duration 5 clip.mp4 'What changed in the audio?'`.
One analysis may run at a time. If authentication, quota or native audio fails, the
tool reports an error without switching providers. For an update, stage and verify a
new image before moving the `wendy-media:active` tag. The bot loads that tag on each call.
