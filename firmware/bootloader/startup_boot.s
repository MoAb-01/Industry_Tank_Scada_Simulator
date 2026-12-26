/**
 * Immutable Sector 0 Bootloader startup for STM32F407VG (ARM Cortex-M4F).
 * Linked at 0x08000000 (16 KB Sector 0). Zero FreeRTOS / libc CRT0 overhead.
 */
    .syntax unified
    .cpu cortex-m4
    .fpu fpv4-sp-d16
    .thumb

.global g_boot_vectors
.global Boot_Reset_Handler
.global Boot_Default_Handler

.word _sidata
.word _sdata
.word _edata
.word _sbss
.word _ebss

    .section .text.Boot_Reset_Handler,"ax",%progbits
    .type Boot_Reset_Handler, %function
Boot_Reset_Handler:
    /* Mask interrupts during bootloader execution */
    cpsid i

    /* Initialize Main Stack Pointer */
    ldr r0, =_estack
    mov sp, r0

    /* Point VTOR to Sector 0 bootloader vector table */
    ldr r0, =0xE000ED08
    ldr r1, =0x08000000
    str r1, [r0]
    dsb
    isb

    /* Copy .data from Flash (_sidata) to SRAM (_sdata.._edata) */
    ldr r0, =_sdata
    ldr r1, =_edata
    ldr r2, =_sidata
    movs r3, #0
    b Boot_CopyDataLoop

Boot_CopyData:
    ldr r4, [r2, r3]
    str r4, [r0, r3]
    adds r3, r3, #4

Boot_CopyDataLoop:
    adds r4, r0, r3
    cmp r4, r1
    bcc Boot_CopyData

    /* Zero-fill .bss (_sbss.._ebss) */
    ldr r2, =_sbss
    ldr r4, =_ebss
    movs r3, #0
    b Boot_ZeroBssLoop

Boot_ZeroBss:
    str r3, [r2]
    adds r2, r2, #4

Boot_ZeroBssLoop:
    cmp r2, r4
    bcc Boot_ZeroBss

    /* Enter C bootloader entry point (never returns) */
    bl bootloader_main

Boot_Hang:
    b Boot_Hang
    .size Boot_Reset_Handler, .-Boot_Reset_Handler

    .section .text.Boot_Default_Handler,"ax",%progbits
    .type Boot_Default_Handler, %function
Boot_Default_Handler:
    /* On unexpected bootloader fault, trigger SYSRESETREQ for safe recovery */
    dsb
    ldr r0, =0xE000ED0C
    ldr r1, =0x05FA0004
    str r1, [r0]
    dsb
Boot_FaultLoop:
    b Boot_FaultLoop
    .size Boot_Default_Handler, .-Boot_Default_Handler

    .section .isr_vector,"a",%progbits
    .type g_boot_vectors, %object
g_boot_vectors:
    .word _estack                   /*  0: Initial MSP */
    .word Boot_Reset_Handler        /*  1: Reset */
    .word Boot_Default_Handler      /*  2: NMI */
    .word Boot_Default_Handler      /*  3: HardFault */
    .word Boot_Default_Handler      /*  4: MemManage */
    .word Boot_Default_Handler      /*  5: BusFault */
    .word Boot_Default_Handler      /*  6: UsageFault */
    .word 0                         /*  7: Reserved */
    .word 0                         /*  8: Reserved */
    .word 0                         /*  9: Reserved */
    .word 0                         /* 10: Reserved */
    .word Boot_Default_Handler      /* 11: SVCall */
    .word Boot_Default_Handler      /* 12: DebugMon */
    .word 0                         /* 13: Reserved */
    .word Boot_Default_Handler      /* 14: PendSV */
    .word Boot_Default_Handler      /* 15: SysTick */
    .size g_boot_vectors, .-g_boot_vectors
