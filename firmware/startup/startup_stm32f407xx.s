/**
 * Bare-metal startup code for STM32F407VG (ARM Cortex-M4F) + FreeRTOS.
 * Enables FPU (CPACR CP10/CP11) before executing any C code.
 */
    .syntax unified
    .cpu cortex-m4
    .fpu fpv4-sp-d16
    .thumb

.global g_pfnVectors
.global Default_Handler

.word _sidata
.word _sdata
.word _edata
.word _sbss
.word _ebss

    .section .text.Reset_Handler
    .weak Reset_Handler
    .type Reset_Handler, %function
Reset_Handler:
    /* Set stack pointer */
    ldr r0, =_estack
    mov sp, r0

    /* Enable FPU: SCB->CPACR (0xE000ED88) |= (0xF << 20) */
    ldr r0, =0xE000ED88
    ldr r1, [r0]
    orr r1, r1, #(0xF << 20)
    str r1, [r0]
    dsb
    isb

    /* Copy .data section from Flash (_sidata) to SRAM (_sdata.._edata) */
    ldr r0, =_sdata
    ldr r1, =_edata
    ldr r2, =_sidata
    movs r3, #0
    b LoopCopyDataInit

CopyDataInit:
    ldr r4, [r2, r3]
    str r4, [r0, r3]
    adds r3, r3, #4

LoopCopyDataInit:
    adds r4, r0, r3
    cmp r4, r1
    bcc CopyDataInit

    /* Zero-fill .bss section (_sbss.._ebss) */
    ldr r2, =_sbss
    ldr r4, =_ebss
    movs r3, #0
    b LoopFillZerobss

FillZerobss:
    str r3, [r2]
    adds r2, r2, #4

LoopFillZerobss:
    cmp r2, r4
    bcc FillZerobss

    /* Minimal system init (VTOR, NVIC PRIGROUP) */
    bl SystemInit

    /* Call main */
    bl main

LoopForever:
    b LoopForever
    .size Reset_Handler, .-Reset_Handler

    .section .text.Default_Handler,"ax",%progbits
    .type Default_Handler, %function
Default_Handler:
Infinite_Loop:
    b Infinite_Loop
    .size Default_Handler, .-Default_Handler

    .section .isr_vector,"a",%progbits
    .type g_pfnVectors, %object
g_pfnVectors:
    /* Cortex-M4 Core Exceptions (0..15) */
    .word _estack                   /*  0: Initial Stack Pointer */
    .word Reset_Handler             /*  1: Reset */
    .word NMI_Handler               /*  2: NMI */
    .word HardFault_Handler         /*  3: HardFault */
    .word MemManage_Handler         /*  4: MemManage */
    .word BusFault_Handler          /*  5: BusFault */
    .word UsageFault_Handler        /*  6: UsageFault */
    .word 0                         /*  7: Reserved */
    .word 0                         /*  8: Reserved */
    .word 0                         /*  9: Reserved */
    .word 0                         /* 10: Reserved */
    .word vPortSVCHandler           /* 11: SVCall -> FreeRTOS */
    .word DebugMon_Handler          /* 12: DebugMon */
    .word 0                         /* 13: Reserved */
    .word xPortPendSVHandler        /* 14: PendSV -> FreeRTOS */
    .word xPortSysTickHandler       /* 15: SysTick -> FreeRTOS */

    /* STM32F407 External Interrupts (IRQ 0..81) */
    .word Default_Handler           /* IRQ  0: WWDG */
    .word Default_Handler           /* IRQ  1: PVD */
    .word Default_Handler           /* IRQ  2: TAMP_STAMP */
    .word Default_Handler           /* IRQ  3: RTC_WKUP */
    .word Default_Handler           /* IRQ  4: FLASH */
    .word Default_Handler           /* IRQ  5: RCC */
    .word Default_Handler           /* IRQ  6: EXTI0 */
    .word Default_Handler           /* IRQ  7: EXTI1 */
    .word Default_Handler           /* IRQ  8: EXTI2 */
    .word Default_Handler           /* IRQ  9: EXTI3 */
    .word Default_Handler           /* IRQ 10: EXTI4 */
    .word Default_Handler           /* IRQ 11: DMA1_Stream0 */
    .word Default_Handler           /* IRQ 12: DMA1_Stream1 */
    .word Default_Handler           /* IRQ 13: DMA1_Stream2 */
    .word Default_Handler           /* IRQ 14: DMA1_Stream3 */
    .word Default_Handler           /* IRQ 15: DMA1_Stream4 */
    .word Default_Handler           /* IRQ 16: DMA1_Stream5 */
    .word Default_Handler           /* IRQ 17: DMA1_Stream6 */
    .word Default_Handler           /* IRQ 18: ADC */
    .word Default_Handler           /* IRQ 19: CAN1_TX */
    .word Default_Handler           /* IRQ 20: CAN1_RX0 */
    .word Default_Handler           /* IRQ 21: CAN1_RX1 */
    .word Default_Handler           /* IRQ 22: CAN1_SCE */
    .word Default_Handler           /* IRQ 23: EXTI9_5 */
    .word Default_Handler           /* IRQ 24: TIM1_BRK_TIM9 */
    .word Default_Handler           /* IRQ 25: TIM1_UP_TIM10 */
    .word Default_Handler           /* IRQ 26: TIM1_TRG_COM_TIM11 */
    .word Default_Handler           /* IRQ 27: TIM1_CC */
    .word Default_Handler           /* IRQ 28: TIM2 */
    .word Default_Handler           /* IRQ 29: TIM3 */
    .word Default_Handler           /* IRQ 30: TIM4 */
    .word Default_Handler           /* IRQ 31: I2C1_EV */
    .word Default_Handler           /* IRQ 32: I2C1_ER */
    .word Default_Handler           /* IRQ 33: I2C2_EV */
    .word Default_Handler           /* IRQ 34: I2C2_ER */
    .word Default_Handler           /* IRQ 35: SPI1 */
    .word Default_Handler           /* IRQ 36: SPI2 */
    .word Default_Handler           /* IRQ 37: USART1 */
    .word USART2_IRQHandler         /* IRQ 38: USART2 */
    .word Default_Handler           /* IRQ 39: USART3 */
    .word Default_Handler           /* IRQ 40: EXTI15_10 */
    .word Default_Handler           /* IRQ 41: RTC_Alarm */
    .word Default_Handler           /* IRQ 42: OTG_FS_WKUP */
    .word Default_Handler           /* IRQ 43: TIM8_BRK_TIM12 */
    .word Default_Handler           /* IRQ 44: TIM8_UP_TIM13 */
    .word Default_Handler           /* IRQ 45: TIM8_TRG_COM_TIM14 */
    .word Default_Handler           /* IRQ 46: TIM8_CC */
    .word Default_Handler           /* IRQ 47: DMA1_Stream7 */
    .word Default_Handler           /* IRQ 48: FSMC */
    .word Default_Handler           /* IRQ 49: SDIO */
    .word Default_Handler           /* IRQ 50: TIM5 */
    .word Default_Handler           /* IRQ 51: SPI3 */
    .word Default_Handler           /* IRQ 52: UART4 */
    .word Default_Handler           /* IRQ 53: UART5 */
    .word Default_Handler           /* IRQ 54: TIM6_DAC */
    .word Default_Handler           /* IRQ 55: TIM7 */
    .word Default_Handler           /* IRQ 56: DMA2_Stream0 */
    .word Default_Handler           /* IRQ 57: DMA2_Stream1 */
    .word Default_Handler           /* IRQ 58: DMA2_Stream2 */
    .word Default_Handler           /* IRQ 59: DMA2_Stream3 */
    .word Default_Handler           /* IRQ 60: DMA2_Stream4 */
    .word Default_Handler           /* IRQ 61: ETH */
    .word Default_Handler           /* IRQ 62: ETH_WKUP */
    .word Default_Handler           /* IRQ 63: CAN2_TX */
    .word Default_Handler           /* IRQ 64: CAN2_RX0 */
    .word Default_Handler           /* IRQ 65: CAN2_RX1 */
    .word Default_Handler           /* IRQ 66: CAN2_SCE */
    .word Default_Handler           /* IRQ 67: OTG_FS */
    .word Default_Handler           /* IRQ 68: DMA2_Stream5 */
    .word Default_Handler           /* IRQ 69: DMA2_Stream6 */
    .word Default_Handler           /* IRQ 70: DMA2_Stream7 */
    .word Default_Handler           /* IRQ 71: USART6 */
    .word Default_Handler           /* IRQ 72: I2C3_EV */
    .word Default_Handler           /* IRQ 73: I2C3_ER */
    .word Default_Handler           /* IRQ 74: OTG_HS_EP1_OUT */
    .word Default_Handler           /* IRQ 75: OTG_HS_EP1_IN */
    .word Default_Handler           /* IRQ 76: OTG_HS_WKUP */
    .word Default_Handler           /* IRQ 77: OTG_HS */
    .word Default_Handler           /* IRQ 78: DCMI */
    .word Default_Handler           /* IRQ 79: CRYP */
    .word Default_Handler           /* IRQ 80: HASH_RNG */
    .word Default_Handler           /* IRQ 81: FPU */

    .size g_pfnVectors, .-g_pfnVectors

    .weak NMI_Handler
    .thumb_set NMI_Handler, Default_Handler

    .weak HardFault_Handler
    .thumb_set HardFault_Handler, Default_Handler

    .weak MemManage_Handler
    .thumb_set MemManage_Handler, Default_Handler

    .weak BusFault_Handler
    .thumb_set BusFault_Handler, Default_Handler

    .weak UsageFault_Handler
    .thumb_set UsageFault_Handler, Default_Handler

    .weak DebugMon_Handler
    .thumb_set DebugMon_Handler, Default_Handler

    .weak USART2_IRQHandler
    .thumb_set USART2_IRQHandler, Default_Handler
