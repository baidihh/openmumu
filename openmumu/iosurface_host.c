// 创建一个全局 IOSurface，并把它的 ID 打印到 stdout。
// MuMuEmulator 启动参数 --thumbnail_surface 需要这个 ID。
#include <CoreFoundation/CoreFoundation.h>
#include <IOSurface/IOSurface.h>
#include <stdio.h>
#include <stdlib.h>

int main(int argc, char **argv) {
    int width = argc > 1 ? atoi(argv[1]) : 320;
    int height = argc > 2 ? atoi(argv[2]) : 180;
    int bytes_per_element = 4;
    int pixel_format = 0x42475241; // 'BGRA'
    int is_global = 1;

    CFMutableDictionaryRef props = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 0, &kCFTypeDictionaryKeyCallBacks,
        &kCFTypeDictionaryValueCallBacks);
    CFNumberRef num_width = CFNumberCreate(NULL, kCFNumberIntType, &width);
    CFNumberRef num_height = CFNumberCreate(NULL, kCFNumberIntType, &height);
    CFNumberRef num_bpe = CFNumberCreate(NULL, kCFNumberIntType, &bytes_per_element);
    CFNumberRef num_format = CFNumberCreate(NULL, kCFNumberIntType, &pixel_format);
    CFNumberRef num_global = CFNumberCreate(NULL, kCFNumberIntType, &is_global);
    CFDictionarySetValue(props, kIOSurfaceWidth, num_width);
    CFDictionarySetValue(props, kIOSurfaceHeight, num_height);
    CFDictionarySetValue(props, kIOSurfaceBytesPerElement, num_bpe);
    CFDictionarySetValue(props, kIOSurfacePixelFormat, num_format);
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    CFDictionarySetValue(props, kIOSurfaceIsGlobal, num_global);
#pragma clang diagnostic pop

    IOSurfaceRef surface = IOSurfaceCreate(props);
    if (!surface) {
        fprintf(stderr, "IOSurfaceCreate failed\n");
        return 2;
    }
    printf("%u\n", IOSurfaceGetID(surface));
    fflush(stdout);
    CFRunLoopRun();
    return 0;
}
