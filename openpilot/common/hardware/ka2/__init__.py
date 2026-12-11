import os

# Horizontal shift of the driving models' input, in model-frame pixels, applied on the KA2 only. Ported from Kommu's
# bukapilot (KA2_MODEL_X_OFFSET_PIX in selfdrive/modeld/modeld.py), which tuned it for the KA2; override it with the
# KA2_MODEL_X_OFFSET_PIX environment variable.
MODEL_X_OFFSET_PIX = float(os.getenv("KA2_MODEL_X_OFFSET_PIX", "-30.0"))
