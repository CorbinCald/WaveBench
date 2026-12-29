# Wave animation preview

![WaveBench's three water layers with thin irregular crests, soft caustic highlights, and fine CRT texture](assets/wave-animation.gif)

All three waves roll through thin, uneven crests with a faint highlight that fades into the water below. Small surface ripples, moving caustics, and fine CRT texture add detail throughout the water. The middle wave has softer highlights; the far wave is dimmer with finer, lighter texture. These differences keep the depth visible even in reduced-color terminals. The background water moves more slowly. A narrow gap follows each nearer crest, keeping rear-water dots from crowding its outline where the waves cross. Height, brightness, and motion build as output arrives.

The waves move by elapsed time, so drawing fewer frames never slows the water down. They are drawn about 30 times a second, which moves a crest about one braille dot per frame on a wide terminal. The light inside the water drifts much more slowly, so nearby frames share it. Frames are drawn less often, but still about 12 times a second, when 30 would take more than a third of a CPU core or when the terminal itself is an SSH connection, which has to receive every frame whole. At least 20 ms after each frame is always left free for keyboard input.

This recording shows the actual terminal progress display in the Acai theme with full color, using simulated streaming updates.
