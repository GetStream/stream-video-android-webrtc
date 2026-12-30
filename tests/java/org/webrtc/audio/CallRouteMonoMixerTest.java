/*
 *  Copyright 2026 The WebRTC project authors. All Rights Reserved.
 *
 *  Use of this source code is governed by the BSD-style license in LICENSE.
 *  Adapted from GetStream/webrtc PR #174 by Rahul Kumar Lohra.
 */

package org.webrtc.audio;

import static com.google.common.truth.Truth.assertThat;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.os.Build;
import org.robolectric.RobolectricTestRunner;
import java.lang.ref.WeakReference;
import java.lang.reflect.Field;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;
import org.robolectric.annotation.Config;
import org.robolectric.shadows.ShadowBuild;
import org.robolectric.util.ReflectionHelpers;

/** Tests for CallRouteMonoMixer. */
@RunWith(RobolectricTestRunner.class)
@Config(manifest = Config.NONE, sdk = Build.VERSION_CODES.TIRAMISU)
public class CallRouteMonoMixerTest {
  private static final int ROUTE_CHECK_BUFFERS = 10;

  private final AudioManager audioManager = mock(AudioManager.class);
  private final AudioTrack audioTrack = mock(AudioTrack.class);
  // Big-endian, like the buffer WebRtcAudioTrack creates. The samples in it are in native order.
  private final ByteBuffer buffer = ByteBuffer.allocateDirect(8);
  private final ByteBuffer samplesView = buffer.duplicate().order(ByteOrder.nativeOrder());
  private CallRouteMonoMixer mixer;

  @Before
  public void setUp() {
    ShadowBuild.setManufacturer("samsung");
    when(audioTrack.getChannelCount()).thenReturn(2);
    when(audioManager.getMode()).thenReturn(AudioManager.MODE_IN_COMMUNICATION);
    mixer = new CallRouteMonoMixer(audioManager);
  }

  @Test
  public void bluetoothCallLinkPlaysBothSides() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    assertThat(play(0, 1000, 400, 200)).isEqualTo(new short[] {500, 500, 300, 300});
  }

  @Test
  public void bluetoothCallLinkIsMixedOnEveryPhone() {
    ShadowBuild.setManufacturer("Google");
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});
  }

  @Test
  public void samsungSpeakerAndEarpieceAreMixedInCallMode() {
    routeTo(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});

    mixer = new CallRouteMonoMixer(audioManager);
    routeTo(AudioDeviceInfo.TYPE_BUILTIN_EARPIECE);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});
  }

  @Test
  public void samsungSpeakerKeepsStereoInNormalMode() {
    when(audioManager.getMode()).thenReturn(AudioManager.MODE_NORMAL);
    routeTo(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void speakerOfOtherPhonesKeepsStereoInCallMode() {
    ShadowBuild.setManufacturer("Google");
    routeTo(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void bluetoothMediaKeepsStereo() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void unknownOutputKeepsStereo() {
    when(audioTrack.getRoutedDevice()).thenReturn(null);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void mixesFromAndroid6WhichCanLookUpTheOutput() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    final int realSdk = Build.VERSION.SDK_INT;
    ReflectionHelpers.setStaticField(
        Build.VERSION.class, "SDK_INT", Build.VERSION_CODES.LOLLIPOP_MR1);
    try {
      assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
      verify(audioTrack, never()).getRoutedDevice();

      ReflectionHelpers.setStaticField(Build.VERSION.class, "SDK_INT", Build.VERSION_CODES.M);
      assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});
    } finally {
      ReflectionHelpers.setStaticField(Build.VERSION.class, "SDK_INT", realSdk);
    }
  }

  @Test
  public void monoPlaybackIsLeftAlone() {
    when(audioTrack.getChannelCount()).thenReturn(1);
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void followsTheOutputDuringPlayback() {
    when(audioManager.getMode()).thenReturn(AudioManager.MODE_NORMAL);
    routeTo(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER);
    playBuffers(ROUTE_CHECK_BUFFERS);

    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO); // a headset connects
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});
    playBuffers(ROUTE_CHECK_BUFFERS - 1);

    routeTo(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER); // and disconnects
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void theLoudestSamplesDoNotOverflow() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    assertThat(play(Short.MAX_VALUE, Short.MAX_VALUE, Short.MIN_VALUE, Short.MIN_VALUE))
        .isEqualTo(
            new short[] {Short.MAX_VALUE, Short.MAX_VALUE, Short.MIN_VALUE, Short.MIN_VALUE});
  }

  @Test
  public void theBufferIsStillReadyToBeWritten() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    play(0, 1000, 0, 1000);
    assertThat(buffer.position()).isEqualTo(0);
    assertThat(buffer.remaining()).isEqualTo(8);
  }

  @Test
  public void trackIdentityIsWeakAndOnlyAllocatedOnRecreation() throws Exception {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    play(0, 1000, 0, 1000);
    Field field = CallRouteMonoMixer.class.getDeclaredField("currentTrack");
    field.setAccessible(true);
    WeakReference<?> original = (WeakReference<?>) field.get(mixer);
    assertThat(original.get()).isSameInstanceAs(audioTrack);
    for (int i = 0; i < 9; i++) play(0, 0, 0, 0);
    assertThat(field.get(mixer)).isSameInstanceAs(original);
    verify(audioTrack, times(1)).getRoutedDevice();
    AudioTrack next = mock(AudioTrack.class);
    when(next.getChannelCount()).thenReturn(2);
    mixer.process(next, buffer, 8);
    assertThat(field.get(mixer)).isNotSameInstanceAs(original);
    assertThat(((WeakReference<?>) field.get(mixer)).get()).isSameInstanceAs(next);
    verify(next, times(1)).getRoutedDevice();
  }

  @Test
  public void clearedWeakIdentityDoesNotReuseOldRoutePolicy() throws Exception {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    play(0, 1000, 0, 1000);
    Field field = CallRouteMonoMixer.class.getDeclaredField("currentTrack");
    field.setAccessible(true);
    ((WeakReference<?>) field.get(mixer)).clear();
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  public void currentBufferAndValidBytesAreUsedWithoutStaleViews() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    play(0, 1000, 0, 1000);
    ByteBuffer next = ByteBuffer.allocateDirect(8);
    next.order(ByteOrder.nativeOrder()).putShort(0, (short) 200).putShort(2, (short) 600);
    next.putShort(4, (short) 123).putShort(6, (short) 456);
    next.order(ByteOrder.BIG_ENDIAN);
    next.position(2);
    mixer.process(audioTrack, next, 4);
    assertThat(next.duplicate().order(ByteOrder.nativeOrder()).getShort(0)).isEqualTo((short) 400);
    assertThat(next.duplicate().order(ByteOrder.nativeOrder()).getShort(4)).isEqualTo((short) 123);
    assertThat(next.position()).isEqualTo(2);
    assertThat(next.limit()).isEqualTo(8);
    assertThat(next.order()).isEqualTo(ByteOrder.BIG_ENDIAN);
    assertThat(samplesView.getShort(0)).isEqualTo((short) 500);
  }

  @Test
  public void invalidFrameSizesAreIgnored() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    samplesView.putShort(0, (short) 123);
    for (int size : new int[] {-4, 0, 2, 12}) mixer.process(audioTrack, buffer, size);
    assertThat(samplesView.getShort(0)).isEqualTo((short) 123);
    verify(audioTrack, never()).getRoutedDevice();
  }

  @Test
  @Config(sdk = 22)
  public void android5DoesNotQueryUnavailableRoutes() {
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {0, 1000, 0, 1000});
  }

  @Test
  @Config(sdk = 23)
  public void android6SupportsRouteMixing() {
    routeTo(AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
    assertThat(play(0, 1000, 0, 1000)).isEqualTo(new short[] {500, 500, 500, 500});
  }

  @Test(expected = IllegalArgumentException.class)
  public void missingAudioManagerIsRejected() {
    new CallRouteMonoMixer(null);
  }

  private void routeTo(int deviceType) {
    AudioDeviceInfo device = mock(AudioDeviceInfo.class);
    when(device.getType()).thenReturn(deviceType);
    when(audioTrack.getRoutedDevice()).thenReturn(device);
  }

  private void playBuffers(int count) {
    for (int i = 0; i < count; i++) {
      play(0, 0, 0, 0);
    }
  }

  /** Fills the buffer as WebRTC does, runs the mixer and returns what would be played. */
  private short[] play(int... samples) {
    for (int i = 0; i < samples.length; i++) {
      samplesView.putShort(i * 2, (short) samples[i]);
    }
    mixer.process(audioTrack, buffer, buffer.limit());
    short[] played = new short[samples.length];
    for (int i = 0; i < played.length; i++) {
      played[i] = samplesView.getShort(i * 2);
    }
    return played;
  }
}
