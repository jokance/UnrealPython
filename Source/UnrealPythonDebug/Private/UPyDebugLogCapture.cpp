#include "UPyDebugLogCapture.h"

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreGlobals.h"
#include "HAL/PlatformTime.h"
#include "Internationalization/Regex.h"
#include "Misc/ScopeLock.h"

FUPyDebugLogCapture::FUPyDebugLogCapture(int32 InMaxEntries)
	: MaxEntries(FMath::Clamp(InMaxEntries, 256, 50000))
{
	RingBuffer.SetNum(MaxEntries);
}

FUPyDebugLogCapture::~FUPyDebugLogCapture()
{
	Unregister();
}

void FUPyDebugLogCapture::Register()
{
	if (bRegistered || !GLog)
	{
		return;
	}
	GLog->AddOutputDevice(this);
	bRegistered = true;
}

void FUPyDebugLogCapture::Unregister()
{
	if (!bRegistered)
	{
		return;
	}
	bRegistered = false;
	if (GLog)
	{
		GLog->RemoveOutputDevice(this);
	}
}

void FUPyDebugLogCapture::Serialize(const TCHAR* V, ELogVerbosity::Type Verbosity, const FName& Category)
{
	if (!V)
	{
		return;
	}

	FScopeLock Lock(&Mutex);
	FUPyDebugLogEntry& Entry = RingBuffer[WriteIndex];
	Entry.Seq = NextSeq++;
	Entry.TimestampSeconds = FPlatformTime::Seconds();
	Entry.Frame = GFrameCounter;
	Entry.Category = Category;
	Entry.Verbosity = Verbosity;
	Entry.Message = V;

	WriteIndex = (WriteIndex + 1) % MaxEntries;
	if (Count < MaxEntries)
	{
		++Count;
	}
}

void FUPyDebugLogCapture::Query(
	const FUPyDebugLogQuery& InQuery,
	TArray<FUPyDebugLogEntry>& OutEntries,
	uint64& OutLatestSeq,
	bool& OutTruncated) const
{
	OutEntries.Reset();
	OutTruncated = false;

	const int32 MaxLimit = FMath::Clamp(InQuery.Limit, 1, 1000);
	const ELogVerbosity::Type MinVerbosity = StringToVerbosity(InQuery.MinVerbosity, ELogVerbosity::All);
	const bool bHasCategory = !InQuery.CategoryFilter.IsEmpty();
	const bool bHasContains = !InQuery.ContainsFilter.IsEmpty();
	const bool bHasRegex = !InQuery.RegexFilter.IsEmpty();
	TUniquePtr<FRegexPattern> CompiledPattern;
	if (bHasRegex)
	{
		CompiledPattern = MakeUnique<FRegexPattern>(InQuery.RegexFilter);
	}

	FScopeLock Lock(&Mutex);
	OutLatestSeq = NextSeq > 1 ? (NextSeq - 1) : 0;
	if (Count == 0)
	{
		return;
	}

	const int32 StartIndex = (Count == MaxEntries) ? WriteIndex : 0;
	for (int32 Offset = 0; Offset < Count; ++Offset)
	{
		const FUPyDebugLogEntry& Entry = RingBuffer[(StartIndex + Offset) % MaxEntries];
		if (Entry.Seq <= InQuery.SinceSeq)
		{
			continue;
		}
		if ((Entry.Verbosity & ELogVerbosity::VerbosityMask) > MinVerbosity)
		{
			continue;
		}
		if (bHasCategory && !Entry.Category.ToString().Contains(InQuery.CategoryFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (bHasContains && !Entry.Message.Contains(InQuery.ContainsFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (CompiledPattern.IsValid())
		{
			FRegexMatcher Matcher(*CompiledPattern, Entry.Message);
			if (!Matcher.FindNext())
			{
				continue;
			}
		}

		if (OutEntries.Num() >= MaxLimit)
		{
			OutTruncated = true;
			break;
		}
		OutEntries.Add(Entry);
	}
}

uint64 FUPyDebugLogCapture::GetLatestSeq() const
{
	FScopeLock Lock(&Mutex);
	return NextSeq > 1 ? (NextSeq - 1) : 0;
}

FString FUPyDebugLogCapture::VerbosityToString(ELogVerbosity::Type Verbosity)
{
	switch (Verbosity & ELogVerbosity::VerbosityMask)
	{
	case ELogVerbosity::Fatal:       return TEXT("Fatal");
	case ELogVerbosity::Error:       return TEXT("Error");
	case ELogVerbosity::Warning:     return TEXT("Warning");
	case ELogVerbosity::Display:     return TEXT("Display");
	case ELogVerbosity::Log:         return TEXT("Log");
	case ELogVerbosity::Verbose:     return TEXT("Verbose");
	case ELogVerbosity::VeryVerbose: return TEXT("VeryVerbose");
	default:                         return TEXT("Log");
	}
}

ELogVerbosity::Type FUPyDebugLogCapture::StringToVerbosity(const FString& VerbosityStr, ELogVerbosity::Type DefaultValue)
{
	if (VerbosityStr.IsEmpty())
	{
		return DefaultValue;
	}
	if (VerbosityStr.Equals(TEXT("Fatal"), ESearchCase::IgnoreCase)) return ELogVerbosity::Fatal;
	if (VerbosityStr.Equals(TEXT("Error"), ESearchCase::IgnoreCase)) return ELogVerbosity::Error;
	if (VerbosityStr.Equals(TEXT("Warning"), ESearchCase::IgnoreCase)) return ELogVerbosity::Warning;
	if (VerbosityStr.Equals(TEXT("Display"), ESearchCase::IgnoreCase)) return ELogVerbosity::Display;
	if (VerbosityStr.Equals(TEXT("Log"), ESearchCase::IgnoreCase)) return ELogVerbosity::Log;
	if (VerbosityStr.Equals(TEXT("Verbose"), ESearchCase::IgnoreCase)) return ELogVerbosity::Verbose;
	if (VerbosityStr.Equals(TEXT("VeryVerbose"), ESearchCase::IgnoreCase)) return ELogVerbosity::VeryVerbose;
	if (VerbosityStr.Equals(TEXT("All"), ESearchCase::IgnoreCase)) return ELogVerbosity::All;
	return DefaultValue;
}

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
