/*
 * Copyright 2026 The WebRTC project authors. All Rights Reserved.
 * Use of this source code is governed by the BSD-style license in LICENSE.
 * Adapted from GetStream/webrtc PR #174; distributed by the Stream WebRTC wrapper.
 */
package org.webrtc.audio;

import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.os.Build;
import java.lang.ref.WeakReference;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;

/**
 * Optional playback processor that preserves both channels on affected mono call routes.
 *
 * <p>Register one instance on each JavaAudioDeviceModule.Builder with setPlaybackAudioProcessor.
 * This same wrapper implementation is shared by native Android and Android hosts of other mobile
 * frameworks. Samsung's speaker/earpiece communication path can discard the right channel; SCO is
 * mono on all manufacturers. Other routes preserve stereo. A sample present on only one side is
 * averaged to half amplitude on both sides when mixing is active.
 *
 * <p>Called synchronously only on the module's playback thread, with borrowed native-endian PCM16.
 * Modifies only complete stereo frames in [0, sizeInBytes), retaining no buffer or strong track
 * reference. Position, limit and byte order are preserved. Route checks run once per ten 10 ms
 * callbacks, or immediately after track recreation. Only recreation allocates a weak identity.
 * Below API 23 route inspection is unavailable and PCM is left unchanged. The generic WebRTC
 * callback owns mute bypass, reusable bulk silence, and exception containment; do not bypass it
 * by invoking this processor asynchronously or writing to the Android track yourself.
 */
public final class CallRouteMonoMixer implements JavaAudioDeviceModule.PlaybackAudioProcessor {
  private static final int BUFFERS_PER_ROUTE_CHECK = 10;
  private final AudioManager audioManager;
  private WeakReference<AudioTrack> currentTrack;
  private int buffersUntilRouteCheck;
  private boolean mixing;

  /** Creates a processor owned by one audio device module; audioManager must not be null. */
  public CallRouteMonoMixer(AudioManager audioManager) {
    if (audioManager == null) {
      throw new IllegalArgumentException("audioManager must not be null");
    }
    this.audioManager = audioManager;
  }

  @Override
  public void process(AudioTrack track, ByteBuffer buffer, int sizeInBytes) {
    if (Build.VERSION.SDK_INT < 23 || track.getChannelCount() != 2 || sizeInBytes <= 0
        || sizeInBytes > buffer.limit() || sizeInBytes % 4 != 0) {
      return;
    }
    if (currentTrack == null || currentTrack.get() != track) {
      currentTrack = new WeakReference<>(track);
      buffersUntilRouteCheck = 0;
      mixing = false;
    }
    if (buffersUntilRouteCheck == 0) {
      mixing = Api23.playsOnlyLeftChannel(track, audioManager);
      buffersUntilRouteCheck = BUFFERS_PER_ROUTE_CHECK;
    }
    buffersUntilRouteCheck--;
    if (!mixing) {
      return;
    }
    ByteOrder order = buffer.order();
    try {
      buffer.order(ByteOrder.nativeOrder());
      for (int offset = 0; offset < sizeInBytes; offset += 4) {
        short mixed = (short) ((buffer.getShort(offset) + buffer.getShort(offset + 2)) / 2);
        buffer.putShort(offset, mixed);
        buffer.putShort(offset + 2, mixed);
      }
    } finally {
      buffer.order(order);
    }
  }

  // Keep API-23-only framework types out of the outer class's signatures for older runtimes.
  private static final class Api23 {
    static boolean playsOnlyLeftChannel(AudioTrack track, AudioManager manager) {
      AudioDeviceInfo device = track.getRoutedDevice();
      if (device == null) {
        return false;
      }
      switch (device.getType()) {
        case AudioDeviceInfo.TYPE_BLUETOOTH_SCO:
          return true;
        case AudioDeviceInfo.TYPE_BUILTIN_SPEAKER:
        case AudioDeviceInfo.TYPE_BUILTIN_EARPIECE:
          // Other manufacturers may play true stereo on their communication speaker path.
          return "samsung".equalsIgnoreCase(Build.MANUFACTURER)
              && manager.getMode() == AudioManager.MODE_IN_COMMUNICATION;
        default:
          return false;
      }
    }
  }
}
