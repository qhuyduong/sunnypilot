#pragma once

// Kommu KA2 (RK3588) hardware video encoder: Rockchip MPP, with RGA for downscaling.
// Ported from bukapilot (MIT, github.com/kommuai/bukapilot).

#include <rk_mpi.h>
#include <rk_venc_cfg.h>
#include <rk_venc_cmd.h>

#include <array>
#include <deque>
#include <limits>

#include "system/loggerd/encoder/encoder.h"
#include "system/loggerd/loggerd.h"

class MppEncoder : public VideoEncoder {
public:
  MppEncoder(const EncoderInfo &encoder_info, int in_width, int in_height);
  ~MppEncoder();
  int encode_frame(VisionBuf* buf, VisionIpcBufExtra *extra);
  void encoder_open();
  void encoder_close();
  void set_bitrate(int bitrate);
  void request_keyframe();

private:
  void apply_bitrate(int bitrate);
  MppBuffer acquire_frame_buffer();
  int drain_packets(bool non_block, size_t max_packets = std::numeric_limits<size_t>::max());

  int segment_num = -1;
  int counter = 0;
  bool is_open = false;
  bool is_downscale = false;

  // input layout (VENUS NV12 from camerad) and MPP frame layout
  int in_stride = 0, in_y_height = 0;
  int hor_stride = 0, ver_stride = 0;
  size_t frame_buf_size = 0;
  int current_bitrate = 0;

  MppCtx mpp_ctx = nullptr;
  MppApi *mpp_mpi = nullptr;
  MppFrame frame = nullptr;
  MppPacket packet = nullptr;
  MppEncCfg cfg = nullptr;
  MppBufferGroup frame_buf_group = nullptr;
  static constexpr size_t FRAME_BUFFER_POOL_SIZE = 6;
  std::array<MppBuffer, FRAME_BUFFER_POOL_SIZE> frame_buffers = {};
  size_t frame_buffer_idx = 0;
  bool output_timeout_non_block = false;

  // frames submitted to MPP but not yet returned as packets, in order
  std::deque<VisionIpcBufExtra> pending_extras;
  static constexpr size_t PENDING_EXTRAS_MAX_INFLIGHT = 8;
  static constexpr size_t DRAIN_BUDGET_PER_FRAME = 2;
  uint64_t drop_overflow_count = 0;

  kj::Array<capnp::byte> codec_header;
};
