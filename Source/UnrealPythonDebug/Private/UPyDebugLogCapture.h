#pragma once

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreMinimal.h"
#include "Misc/OutputDevice.h"
#include "HAL/CriticalSection.h"

struct FUPyDebugLogEntry
{
	uint64 Seq = 0;
	double TimestampSeconds = 0.0;
	uint64 Frame = 0;
	FName Category;
	ELogVerbosity::Type Verbosity = ELogVerbosity::Log;
	FString Message;
};

struct FUPyDebugLogQuery
{
	uint64 SinceSeq = 0;
	FString CategoryFilter;
	FString MinVerbosity;
	FString ContainsFilter;
	FString RegexFilter;
	int32 Limit = 200;
};

class FUPyDebugLogCapture : public FOutputDevice
{
public:
	explicit FUPyDebugLogCapture(int32 InMaxEntries = 5000);
	virtual ~FUPyDebugLogCapture() override;

	void Register();
	void Unregister();

	virtual void Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category) override;
	virtual bool CanBeUsedOnAnyThread() const override { return true; }
	virtual bool CanBeUsedOnMultipleThreads() const override { return true; }

	void Query(const FUPyDebugLogQuery& InQuery, TArray<FUPyDebugLogEntry>& OutEntries, uint64& OutLatestSeq, bool& OutTruncated) const;
	uint64 GetLatestSeq() const;

	static FString VerbosityToString(ELogVerbosity::Type Verbosity);
	static ELogVerbosity::Type StringToVerbosity(const FString& VerbosityStr, ELogVerbosity::Type DefaultValue);

private:
	mutable FCriticalSection Mutex;
	TArray<FUPyDebugLogEntry> RingBuffer;
	int32 MaxEntries = 5000;
	int32 WriteIndex = 0;
	int32 Count = 0;
	uint64 NextSeq = 1;
	bool bRegistered = false;
};

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
