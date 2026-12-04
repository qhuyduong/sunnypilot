// Kommu KA2 (RK3588) hardware video encoder: Rockchip MPP, with RGA for downscaling.
// Ported from bukapilot (MIT, github.com/kommuai/bukapilot). Differences from bukapilot:
//  - input frames use camerad's VENUS NV12 layout (stride/plane padding from nv12_info.h)
//  - no dmabuf zero-copy import; frames are copied into a preallocated MPP buffer pool
//  - GOP comes from EncoderSettings; runtime bitrate changes and keyframe requests are supported

#include "system/loggerd/encoder/mpp_encoder.h"

#include <algorithm>
#include <cassert>
#include <cinttypes>
#include <cstring>
#include <tuple>

#include <mpp_meta.h>
#include <mpp_packet.h>

#include "rga/im2d.h"
#include "rga/rga.h"

#include "common/swaglog.h"
#include "common/util.h"
#include "system/camerad/cameras/nv12_info.h"

#define MPP_ALIGN(x, a) (((x) + ((a) - 1)) & ~((a) - 1))

static const int env_debug_encoder = (getenv("DEBUG_ENCODER") != NULL) ? atoi(getenv("DEBUG_ENCODER")) : 0;

MppEncoder::MppEncoder(const EncoderInfo &encoder_info, int in_width, int in_height)
    : VideoEncoder(encoder_info, in_width, in_height) {
  is_downscale = (in_width != out_width || in_height != out_height);

  uint32_t stride, y_height, uv_height, yuv_size;
  std::tie(stride, y_height, uv_height, yuv_size) = get_nv12_info(in_width, in_height);
  in_stride = stride;
  in_y_height = y_height;

  if (is_downscale) {
    hor_stride = MPP_ALIGN(out_width, 16);
    ver_stride = MPP_ALIGN(out_height, 16);
  } else {
    // encode straight from a copy of the VENUS frame: its stride is 128-aligned and the
    // UV plane starts at stride * y_height, which MPP expresses as hor/ver stride
    hor_stride = in_stride;
    ver_stride = in_y_height;
  }
  frame_buf_size = hor_stride * ver_stride * 3 / 2;
}

MppEncoder::~MppEncoder() {
  encoder_close();
}

void MppEncoder::encoder_open() {
  encoder_close();

  const EncoderSettings settings = encoder_info.get_settings(in_width);
  const bool h264 = settings.encode_type == cereal::EncodeIndex::Type::QCAMERA_H264;
  if (!h264 && settings.encode_type != cereal::EncodeIndex::Type::FULL_H_E_V_C) {
    LOGE("mpp: unsupported encode type %d for %s", (int)settings.encode_type, encoder_info.publish_name);
    return;
  }
  const MppCodingType coding = h264 ? MPP_VIDEO_CodingAVC : MPP_VIDEO_CodingHEVC;

  if (mpp_create(&mpp_ctx, &mpp_mpi) != MPP_OK) {
    LOGE("mpp: mpp_create failed for %s", encoder_info.publish_name);
    mpp_ctx = nullptr;
    mpp_mpi = nullptr;
    return;
  }
  if (mpp_init(mpp_ctx, MPP_CTX_ENC, coding) != MPP_OK ||
      mpp_enc_cfg_init(&cfg) != MPP_OK ||
      mpp_mpi->control(mpp_ctx, MPP_ENC_GET_CFG, cfg) != MPP_OK) {
    LOGE("mpp: init failed for %s", encoder_info.publish_name);
    encoder_close();
    return;
  }

  mpp_enc_cfg_set_u32(cfg, "codec:type", coding);
  mpp_enc_cfg_set_s32(cfg, "split:mode", MPP_ENC_SPLIT_NONE);
  if (h264) {
    mpp_enc_cfg_set_u32(cfg, "h264:profile", 100);
    mpp_enc_cfg_set_u32(cfg, "h264:level", 40);
    mpp_enc_cfg_set_u32(cfg, "h264:cabac_en", 1);
    mpp_enc_cfg_set_s32(cfg, "h264:cabac_idc", 0);
    mpp_enc_cfg_set_s32(cfg, "h264:trans8x8", 1);
    mpp_enc_cfg_set_s32(cfg, "h264:constraint_set", 0);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_init", 35);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_max", 45);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_min", 30);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_max_i", 45);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_min_i", 30);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_ip", 6);
  } else {
    // HEVC needs explicit QP bounds for RC to produce output on KA2 MPP builds
    mpp_enc_cfg_set_s32(cfg, "rc:qp_init", 26);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_max", 51);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_min", 10);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_max_i", 46);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_min_i", 10);
    mpp_enc_cfg_set_s32(cfg, "rc:qp_ip", 2);
  }

  mpp_enc_cfg_set_s32(cfg, "prep:width", out_width);
  mpp_enc_cfg_set_s32(cfg, "prep:height", out_height);
  mpp_enc_cfg_set_s32(cfg, "prep:hor_stride", hor_stride);
  mpp_enc_cfg_set_s32(cfg, "prep:ver_stride", ver_stride);
  mpp_enc_cfg_set_s32(cfg, "prep:format", MPP_FMT_YUV420SP);
  mpp_enc_cfg_set_u32(cfg, "rc:fps_in_num", encoder_info.fps);
  mpp_enc_cfg_set_u32(cfg, "rc:fps_out_num", encoder_info.fps);
  mpp_enc_cfg_set_u32(cfg, "rc:mode", MPP_ENC_RC_MODE_CBR);
  mpp_enc_cfg_set_s32(cfg, "rc:bps_target", settings.bitrate);
  mpp_enc_cfg_set_s32(cfg, "rc:bps_max", settings.bitrate + 100000);
  mpp_enc_cfg_set_s32(cfg, "rc:bps_min", settings.bitrate - 100000);
  current_bitrate = settings.bitrate;
  mpp_enc_cfg_set_u32(cfg, "rc:gop", settings.gop_size);
  if (mpp_mpi->control(mpp_ctx, MPP_ENC_SET_CFG, cfg) != MPP_OK) {
    LOGE("mpp: MPP_ENC_SET_CFG failed for %s", encoder_info.publish_name);
    encoder_close();
    return;
  }

  MppEncHeaderMode header_mode = MPP_ENC_HEADER_MODE_EACH_IDR;
  if (mpp_mpi->control(mpp_ctx, MPP_ENC_SET_HEADER_MODE, &header_mode) != MPP_OK) {
    LOGW("mpp: MPP_ENC_SET_HEADER_MODE failed for %s", encoder_info.publish_name);
  }

  {
    MppPacket hdr_pkt = nullptr;
    uint8_t hdr_buf[1024] = {};
    mpp_packet_init(&hdr_pkt, hdr_buf, sizeof(hdr_buf));
    mpp_packet_set_length(hdr_pkt, 0);
    if (mpp_mpi->control(mpp_ctx, MPP_ENC_GET_HDR_SYNC, hdr_pkt) == MPP_OK) {
      size_t hdr_len = mpp_packet_get_length(hdr_pkt);
      if (hdr_len > 0 && hdr_len <= sizeof(hdr_buf)) {
        codec_header = kj::heapArray<capnp::byte>(hdr_buf, hdr_len);
      }
    } else {
      LOGW("mpp: MPP_ENC_GET_HDR_SYNC failed for %s", encoder_info.publish_name);
    }
    mpp_packet_deinit(&hdr_pkt);
  }

  RK_S64 output_timeout = MPP_TIMEOUT_NON_BLOCK;
  output_timeout_non_block = mpp_mpi->control(mpp_ctx, MPP_SET_OUTPUT_TIMEOUT, &output_timeout) == MPP_OK;

  if (mpp_frame_init(&frame) != MPP_OK) {
    LOGE("mpp: mpp_frame_init failed for %s", encoder_info.publish_name);
    encoder_close();
    return;
  }
  mpp_frame_set_width(frame, out_width);
  mpp_frame_set_height(frame, out_height);
  mpp_frame_set_hor_stride(frame, hor_stride);
  mpp_frame_set_ver_stride(frame, ver_stride);
  mpp_frame_set_fmt(frame, MPP_FMT_YUV420SP);

  if (mpp_buffer_group_get_internal(&frame_buf_group, MPP_BUFFER_TYPE_DRM) != MPP_OK) {
    LOGE("mpp: mpp_buffer_group_get_internal failed for %s", encoder_info.publish_name);
    encoder_close();
    return;
  }
  for (auto &b : frame_buffers) {
    if (mpp_buffer_get(frame_buf_group, &b, frame_buf_size) != MPP_OK) {
      LOGE("mpp: mpp_buffer_get failed for %s", encoder_info.publish_name);
      encoder_close();
      return;
    }
  }
  frame_buffer_idx = 0;

  pending_extras.clear();
  drop_overflow_count = 0;
  is_open = true;
  segment_num++;
  counter = 0;
}

void MppEncoder::encoder_close() {
  if (is_open && !pending_extras.empty()) {
    (void)drain_packets(false);
  }
  for (auto &b : frame_buffers) {
    if (b != nullptr) {
      mpp_buffer_put(b);
      b = nullptr;
    }
  }
  if (frame_buf_group != nullptr) {
    mpp_buffer_group_put(frame_buf_group);
    frame_buf_group = nullptr;
  }
  if (cfg != nullptr) {
    mpp_enc_cfg_deinit(cfg);
    cfg = nullptr;
  }
  if (frame != nullptr) {
    mpp_frame_deinit(&frame);
    frame = nullptr;
  }
  if (mpp_ctx != nullptr) {
    mpp_destroy(mpp_ctx);
    mpp_ctx = nullptr;
    mpp_mpi = nullptr;
  }
  codec_header = nullptr;
  pending_extras.clear();
  output_timeout_non_block = false;
  is_open = false;
}

void MppEncoder::apply_bitrate(int bitrate) {
  mpp_enc_cfg_set_s32(cfg, "rc:bps_target", bitrate);
  mpp_enc_cfg_set_s32(cfg, "rc:bps_max", bitrate + 100000);
  mpp_enc_cfg_set_s32(cfg, "rc:bps_min", std::max(bitrate - 100000, 1));
  if (mpp_mpi->control(mpp_ctx, MPP_ENC_SET_CFG, cfg) != MPP_OK) {
    LOGE("mpp: failed to set bitrate %d for %s", bitrate, encoder_info.publish_name);
  }
}

void MppEncoder::set_bitrate(int bitrate) {
  // encoderd calls this every frame for live streams; only reconfigure on change
  if (!is_open || bitrate <= 0 || bitrate == current_bitrate) return;
  apply_bitrate(bitrate);
  current_bitrate = bitrate;
}

void MppEncoder::request_keyframe() {
  if (!is_open) return;
  if (mpp_mpi->control(mpp_ctx, MPP_ENC_SET_IDR_FRAME, nullptr) != MPP_OK) {
    LOGE("mpp: keyframe request failed for %s", encoder_info.publish_name);
  }
}

MppBuffer MppEncoder::acquire_frame_buffer() {
  MppBuffer b = frame_buffers[frame_buffer_idx];
  frame_buffer_idx = (frame_buffer_idx + 1) % frame_buffers.size();
  return b;
}

int MppEncoder::encode_frame(VisionBuf* buf, VisionIpcBufExtra *extra) {
  if (!is_open) return -1;
  assert(buf->width == (size_t)in_width);
  assert(buf->height == (size_t)in_height);
  assert(buf->stride == (size_t)in_stride);

  // never let the in-flight backlog grow without bound
  if (pending_extras.size() >= PENDING_EXTRAS_MAX_INFLIGHT) {
    (void)drain_packets(false, DRAIN_BUDGET_PER_FRAME);
  }
  if (pending_extras.size() >= PENDING_EXTRAS_MAX_INFLIGHT) {
    if ((drop_overflow_count++ % 100) == 0) {
      LOGW("mpp: dropping frame, in_flight=%zu drops=%" PRIu64, pending_extras.size(), drop_overflow_count);
    }
    return -2;
  }

  MppBuffer mpp_buf = acquire_frame_buffer();
  uint8_t *dst = (uint8_t *)mpp_buffer_get_ptr(mpp_buf);
  if (is_downscale) {
    rga_buffer_t src_img = wrapbuffer_virtualaddr(buf->addr, in_width, in_height, RK_FORMAT_YCbCr_420_SP,
                                                  in_stride, in_y_height);
    rga_buffer_t dst_img = wrapbuffer_virtualaddr(dst, out_width, out_height, RK_FORMAT_YCbCr_420_SP,
                                                  hor_stride, ver_stride);
    if (imresize(src_img, dst_img) != IM_STATUS_SUCCESS) {
      LOGE("mpp: RGA imresize failed for %s", encoder_info.publish_name);
      return -1;
    }
  } else {
    // same layout on both sides: Y plane then UV plane at stride * y_height
    memcpy(dst, buf->y, (size_t)in_stride * in_y_height);
    memcpy(dst + (size_t)hor_stride * ver_stride, buf->uv, (size_t)in_stride * (in_height / 2));
  }

  mpp_frame_set_buffer(frame, mpp_buf);
  if (mpp_mpi->encode_put_frame(mpp_ctx, frame) != MPP_OK) {
    LOGE("mpp: encode_put_frame failed for %s", encoder_info.publish_name);
    return -1;
  }
  pending_extras.push_back(*extra);
  return drain_packets(output_timeout_non_block, DRAIN_BUDGET_PER_FRAME) < 0 ? -1 : counter;
}

int MppEncoder::drain_packets(bool non_block, size_t max_packets) {
  size_t drained = 0;
  while (!pending_extras.empty() && drained < max_packets) {
    if (non_block && mpp_mpi->poll(mpp_ctx, MPP_PORT_OUTPUT, MPP_POLL_NON_BLOCK) != MPP_OK) {
      break;
    }
    if (mpp_mpi->encode_get_packet(mpp_ctx, &packet) != MPP_OK || packet == nullptr) {
      break;
    }

    kj::Array<capnp::byte> owned_payload;
    kj::ArrayPtr<capnp::byte> payload;
    uint8_t *pkt_pos = (uint8_t *)mpp_packet_get_pos(packet);
    size_t pkt_len = mpp_packet_get_length(packet);
    if (pkt_pos != nullptr && pkt_len > 0) {
      payload = kj::arrayPtr<capnp::byte>(pkt_pos, pkt_len);
    } else if (const MppPktSeg *seg_head = mpp_packet_get_segment_info(packet)) {
      // some MPP builds only fill the segment list
      uint8_t *base = (uint8_t *)mpp_packet_get_data(packet);
      size_t total = 0;
      for (const MppPktSeg *it = seg_head; it != nullptr; it = it->next) total += it->len;
      if (base != nullptr && total > 0) {
        owned_payload = kj::heapArray<capnp::byte>(total);
        size_t off = 0;
        for (const MppPktSeg *it = seg_head; it != nullptr; it = it->next) {
          memcpy(owned_payload.begin() + off, base + it->offset, it->len);
          off += it->len;
        }
        payload = owned_payload.asPtr();
      }
    }

    if (payload.size() > 0) {
      VisionIpcBufExtra extra = pending_extras.front();
      pending_extras.pop_front();

      RK_S32 is_intra = 0;
      if (mpp_packet_has_meta(packet)) {
        mpp_meta_get_s32_d(mpp_packet_get_meta(packet), KEY_OUTPUT_INTRA, &is_intra, 0);
      }
      if (env_debug_encoder) {
        printf("%20s got %8zu bytes idx %4d id %8d%s\n", encoder_info.publish_name, payload.size(),
               counter, extra.frame_id, is_intra ? " [I]" : "");
      }
      publisher_publish(segment_num, counter, extra, is_intra ? V4L2_BUF_FLAG_KEYFRAME : 0,
                        codec_header.asPtr(), payload);
      counter++;
    }

    mpp_packet_deinit(&packet);
    packet = nullptr;
    drained++;
  }
  return 0;
}
